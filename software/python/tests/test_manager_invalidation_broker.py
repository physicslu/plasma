import threading

import unittest

from plasma_manager.poller import FleetPoller, InvalidationBroker


def test_coalescing_is_bounded_and_reconnect_requires_resync():
    broker = InvalidationBroker(max_subscribers=1)
    subscriber = broker.subscribe()
    with unittest.TestCase().assertRaises(RuntimeError):
        broker.subscribe()
    for _ in range(10000):
        broker.publish("fleet")
        broker.publish("cycle")
    assert broker.wait(subscriber, 0) == {"resync", "fleet", "cycle"}
    assert broker.wait(subscriber, 0) == set()
    broker.unsubscribe(subscriber)
    assert broker.wait(subscriber, 0) is None
    assert broker.wait(broker.subscribe(), 0) == {"resync"}


def test_independent_subscribers_and_shutdown_wake_waiters():
    broker = InvalidationBroker()
    first, second = broker.subscribe(), broker.subscribe()
    broker.wait(first, 0)
    broker.wait(second, 0)
    broker.publish("batch")
    assert broker.wait(first, 0) == {"batch"}
    assert broker.wait(second, 0) == {"batch"}
    started = threading.Event()
    result = []
    def wait():
        started.set()
        result.append(broker.wait(first, 5))
    thread = threading.Thread(target=wait)
    thread.start()
    assert started.wait(1)
    broker.close()
    thread.join(1)
    assert not thread.is_alive()
    assert result == [None]
    with unittest.TestCase().assertRaises(RuntimeError):
        broker.subscribe()
    with unittest.TestCase().assertRaises(ValueError):
        broker.publish("unexpected")


def test_fleet_publishes_only_after_successful_refresh():
    class Source:
        def fleet_snapshot(self):
            return {"ppus": []}
    broker = InvalidationBroker()
    subscriber = broker.subscribe()
    broker.wait(subscriber, 0)
    poller = FleetPoller(Source(), 1, invalidations=broker)
    poller.refresh()
    assert broker.wait(subscriber, 0) == {"fleet"}


if __name__ == "__main__":
    test_coalescing_is_bounded_and_reconnect_requires_resync()
    test_independent_subscribers_and_shutdown_wake_waiters()
    test_fleet_publishes_only_after_successful_refresh()

def test_synthetic_32_ppu_256_site_notifications_and_slow_subscriber():
    import copy
    import json
    import resource
    import time

    import pytest

    class Source:
        tick = 0
        state = "idle"
        failure = False

        def fleet_snapshot(self):
            if self.failure:
                raise RuntimeError("synthetic refresh failure")
            self.tick += 1
            stamp = str(self.tick)
            ppus = []
            for ppu_id in range(32):
                sites = [{"site_id": i + 1, "state": self.state if ppu_id == 0 and i == 0 else "idle"}
                         for i in range(8)]
                ppus.append({"ppu": {"ppu_id": str(ppu_id)}, "sites": sites,
                             "observation": {"state": "current", "stale": False,
                                             "last_success_at": stamp, "stale_age_s": 0},
                             "last_known": {"observed_at": stamp, "sites": copy.deepcopy(sites)}})
            return {"observed_at": stamp, "ppus": ppus}

    source = Source()
    broker = InvalidationBroker()
    tokens = [broker.subscribe() for _ in range(64)]
    for token in tokens:
        assert broker.wait(token, 0) == {"resync"}
    with pytest.raises(RuntimeError):
        broker.subscribe()
    poller = FleetPoller(source, 1, invalidations=broker)
    poller.refresh()
    for token in tokens:
        assert broker.wait(token, 0) == {"fleet"}

    wall_start, cpu_start = time.perf_counter(), time.process_time()
    # Clock-only observations must not cause browser snapshot requests.
    for _ in range(100):
        poller.refresh()
    elapsed = time.perf_counter() - wall_start
    cpu = time.process_time() - cpu_start
    assert poller.snapshot()["observed_at"] == "101"
    assert all(broker.wait(token, 0) == set() for token in tokens)
    source.state = "running"
    notify_start = time.perf_counter()
    poller.refresh()
    assert broker.wait(tokens[0], 0) == {"fleet"}
    notify_ms = (time.perf_counter() - notify_start) * 1000

    # Producer never waits on a slow reader; all pending topics coalesce.
    for _ in range(10000):
        broker.publish("batch")
        broker.publish("cycle")
    assert broker.wait(tokens[-1], 0) == {"fleet", "batch", "cycle"}
    assert broker.wait(tokens[-1], 0) == set()
    for token in tokens[:-1]:
        broker.wait(token, 0)
    source.failure = True
    with pytest.raises(RuntimeError):
        poller.refresh()
    assert broker.wait(tokens[0], 0) == {"fleet"}
    assert poller.snapshot()["cache"]["last_refresh_error"]
    with pytest.raises(RuntimeError):
        poller.refresh()
    assert broker.wait(tokens[0], 0) == set()
    source.failure = False
    poller.refresh()
    assert broker.wait(tokens[0], 0) == {"fleet"}
    assert poller.snapshot()["cache"]["last_refresh_error"] is None
    broker.close()
    assert all(broker.wait(token, 0) is None for token in tokens)
    print("SSE_SYNTHETIC_32_PPU " + json.dumps({
        "ppus": 32, "sites": 256, "subscribers": 64,
        "unchanged_refreshes": 100, "unchanged_invalidations": 0,
        "wall_ms_per_refresh": elapsed * 10,
        "cpu_ms_per_refresh": cpu * 10,
        "notification_ms": notify_ms,
        "process_peak_rss_kib_linux": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        "scope": "synthetic in-process snapshot and broker, no PPU transport or browser",
    }, sort_keys=True))
