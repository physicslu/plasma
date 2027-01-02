from __future__ import annotations

from copy import deepcopy
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any, Callable, Protocol


class FleetSnapshotSource(Protocol):
    def fleet_snapshot(self) -> dict[str, Any]: ...


def _notification_view(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Ignore observation clock ticks, not PPU/Site state or health changes.

    REST still returns the full, fresh observation including timestamps.
    Only these Manager-owned observation metadata fields are excluded.
    """
    view = {key: value for key, value in snapshot.items() if key != "observed_at"}
    if isinstance(view.get("ppus"), list):
        ppus = []
        for item in view["ppus"]:
            if not isinstance(item, dict):
                ppus.append(item)
                continue
            ppu = dict(item)
            if isinstance(ppu.get("observation"), dict):
                ppu["observation"] = {
                    key: value for key, value in ppu["observation"].items()
                    if key not in {"last_success_at", "stale_age_s"}
                }
            if isinstance(ppu.get("last_known"), dict):
                ppu["last_known"] = {
                    key: value for key, value in ppu["last_known"].items()
                    if key != "observed_at"
                }
            ppus.append(ppu)
        view["ppus"] = ppus
    return view


class FleetPoller:
    """Background fleet polling with a thread-safe last-completed snapshot cache."""

    def __init__(self, source: FleetSnapshotSource, poll_interval_s: float, *,
                 invalidations: InvalidationBroker | None = None) -> None:
        if poll_interval_s <= 0:
            raise ValueError("poll_interval_s must be positive")
        self.source = source
        self.invalidations = invalidations
        self.poll_interval_s = float(poll_interval_s)
        self._state_lock = Lock()
        self._lifecycle_lock = Lock()
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._snapshot: dict[str, Any] | None = None
        self._last_refresh_monotonic: float | None = None
        self._last_refresh_error: str | None = None
        #: Work run after every poll round, on this thread (UEL-01 CR09: the
        #: event log's idle flush). A failure never stops polling.
        self.after_poll: list[Callable[[], Any]] = []
        if hasattr(source, "stopping"):     # a long round then starts no more reads
            source.stopping = self._stop_event.is_set

    def start(self, *, prime_cache: bool = True) -> None:
        """Start periodic polling.

        By default the historical contract is preserved: one refresh primes the
        cache synchronously before ``start`` returns. Product service startup can
        set ``prime_cache=False`` so PPU transport latency cannot block Manager
        liveness; in that mode the first refresh runs immediately in the poller
        thread and later refreshes continue at the configured interval.
        """
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            if prime_cache:
                self.refresh()
            self._thread = Thread(
                target=self._run,
                args=(not prime_cache,),
                name="plasma-manager-fleet-poller",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout_s: float | None = None) -> None:
        with self._lifecycle_lock:
            thread = self._thread
            if thread is None:
                return
            self._stop_event.set()
            thread.join(timeout_s)
            if thread.is_alive():
                raise RuntimeError("Plasma Manager fleet poller did not stop within timeout")
            self._thread = None

    def refresh(self) -> dict[str, Any]:
        """Perform one fleet poll and atomically publish the completed snapshot."""
        try:
            snapshot = self.source.fleet_snapshot()
        except Exception as exc:
            with self._state_lock:
                error = f"{type(exc).__name__}: {exc}"
                changed = self._last_refresh_error != error
                self._last_refresh_error = error
            if changed and self.invalidations is not None:
                self.invalidations.publish("fleet")
            raise

        with self._state_lock:
            changed = self.invalidations is not None and (
                self._snapshot is None or self._last_refresh_error is not None
                or _notification_view(self._snapshot) != _notification_view(snapshot))
            self._snapshot = snapshot
            self._last_refresh_monotonic = monotonic()
            self._last_refresh_error = None
        if changed and self.invalidations is not None:
            self.invalidations.publish("fleet")
        return snapshot

    def shared_control_check(self) -> None:
        from .shared_control import SharedControlError
        with self._state_lock:
            if (self._thread is None or not self._thread.is_alive()
                    or self._stop_event.is_set()):
                raise SharedControlError("FLEET_POLLER_NOT_RUNNING")
            if not isinstance(self._snapshot, dict) or not isinstance(self._snapshot.get("ppus"), list):
                raise SharedControlError("FLEET_CACHE_UNINITIALIZED_OR_INVALID")
            if self._last_refresh_error is not None:
                raise SharedControlError("FLEET_SHARED_REFRESH_FAILED")

    def snapshot(self) -> dict[str, Any]:
        """Return the cached snapshot without contacting any PPU."""
        with self._state_lock:
            if self._snapshot is None or self._last_refresh_monotonic is None:
                raise RuntimeError("Plasma Manager fleet snapshot cache is not initialized")
            snapshot = deepcopy(self._snapshot)
            age_s = max(0.0, monotonic() - self._last_refresh_monotonic)
            refresh_error = self._last_refresh_error

        snapshot["cache"] = {
            "mode": "background",
            "poll_interval_s": self.poll_interval_s,
            "age_s": round(age_s, 3),
            "last_refresh_error": refresh_error,
        }
        return snapshot

    def _pause_s(self) -> float:
        """The source may ask for an earlier round, never for a later one."""
        ask = getattr(self.source, "next_round_s", None)
        try:
            return self.poll_interval_s if ask is None else min(self.poll_interval_s, ask())
        except Exception:  # noqa: BLE001 - the configured interval always holds
            return self.poll_interval_s

    def _run(self, refresh_immediately: bool = False) -> None:
        if refresh_immediately and not self._stop_event.is_set():
            try:
                self.refresh()
            except Exception:
                # Service startup must not depend on PPU reachability. Preserve the
                # refresh error and retry after the configured interval.
                pass
        while not self._stop_event.wait(self._pause_s()):
            try:
                self.refresh()
            except Exception:
                # Keep serving the last completed snapshot. The cache metadata exposes
                # the refresh failure while the next interval attempts recovery.
                pass
            for work in list(self.after_poll):
                try:
                    work()
                except Exception:  # noqa: BLE001 - the owner latches its own failure
                    pass


class InvalidationBroker:
    """Bounded, coalesced wakeups; snapshots and the Cycle ledger remain authoritative."""

    TOPICS = frozenset({"fleet", "batch", "cycle"})

    def __init__(self, max_subscribers: int = 64) -> None:
        from threading import Condition
        if max_subscribers < 1:
            raise ValueError("max_subscribers must be positive")
        self._condition = Condition()
        self._subscribers: dict[object, set[str]] = {}
        self._max_subscribers = max_subscribers
        self._closed = False

    def subscribe(self) -> object:
        with self._condition:
            if self._closed or len(self._subscribers) >= self._max_subscribers:
                raise RuntimeError("invalidation subscriptions unavailable")
            token = object()
            # Every connection, including reconnects, must refresh its snapshots.
            self._subscribers[token] = {"resync"}
            return token

    def unsubscribe(self, token: object) -> None:
        with self._condition:
            self._subscribers.pop(token, None)
            self._condition.notify_all()

    def publish(self, topic: str) -> None:
        if topic not in self.TOPICS:
            raise ValueError("unknown invalidation topic")
        with self._condition:
            for pending in self._subscribers.values():
                pending.add(topic)
            self._condition.notify_all()

    def wait(self, token: object, timeout: float) -> set[str] | None:
        """Return pending topics, an empty set on heartbeat, or None on closure."""
        with self._condition:
            self._condition.wait_for(
                lambda: self._closed or token not in self._subscribers
                or bool(self._subscribers[token]), timeout=timeout)
            if self._closed or token not in self._subscribers:
                return None
            pending = self._subscribers[token]
            result = pending.copy()
            pending.clear()
            return result

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._subscribers.clear()
            self._condition.notify_all()
