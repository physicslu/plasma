"""PPU side of the pre-start time sync: read UTC, or move it by a difference.

The Controller is the only time base and does the comparison. It never sends a
time, only a signed difference: a request that arrives late cannot set an old
time. Only CLOCK_REALTIME is touched; durations use the monotonic clock.
"""
from __future__ import annotations

import time
from typing import Any, Callable


def _step(difference_ns: int) -> None:
    time.clock_settime_ns(time.CLOCK_REALTIME, time.time_ns() + difference_ns)


class SystemClock:
    """``step`` is injected by Host tests, which never touch the real clock."""

    def __init__(self, step: Callable[[int], None] = _step,
                 read: Callable[[], int] = time.time_ns) -> None:
        self.step = step
        self.read = read

    def execute(self, *, adjust_ms: int) -> dict[str, Any]:
        status, warning = "OBSERVED", None
        if adjust_ms:
            try:
                self.step(adjust_ms * 1_000_000)
                status = "ADJUSTED"
            except AttributeError:
                status, warning = "UNSUPPORTED", "CLOCK_SETTIME_UNSUPPORTED"
            except PermissionError:
                status, warning = "FAILED", "CLOCK_PERMISSION_DENIED"
            except (OSError, OverflowError, ValueError) as exc:
                status, warning = "FAILED", "CLOCK_" + type(exc).__name__.upper()
        return {"status": status, "warning_code": warning,
                "adjustment_performed": status == "ADJUSTED",
                "ppu_utc_ms": self.read() // 1_000_000}
