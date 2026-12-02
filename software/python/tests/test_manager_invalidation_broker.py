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
