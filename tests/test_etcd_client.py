#!/usr/bin/env python
# encoding: utf-8
"""Unit tests for EtcdClient using an injected fake etcd client.

No real etcd and no etcd3 package are required: EtcdClient(client=<fake>) skips
the lazy etcd3 import entirely. These pin OUR logic -- lease+put wiring, the
keepalive refresh loop's stop behavior and error tolerance, event extraction,
and pub/sub key shape -- not etcd itself.
"""
import unittest

from utils.etcd_client import EtcdClient


class _FakeLease:
    def __init__(self, ttl, lease_id=42):
        self.ttl = ttl
        self.ID = lease_id
        self.granted = False
        self.refresh_calls = 0
        self.revoked = False
        self.refresh_should_raise = False

    def grant(self):
        self.granted = True

    def refresh(self):
        self.refresh_calls += 1
        if self.refresh_should_raise:
            raise RuntimeError("etcd blip")

    def revoke(self):
        self.revoked = True


class _FakeWatcher:
    def __init__(self):
        self.cb = None
        self.ran = False
        self.stopped = False

    def onEvent(self, cb):
        self.cb = cb

    def runDaemon(self):
        self.ran = True

    def stop(self):
        self.stopped = True

    def fire(self, event):
        self.cb(event)


class _FakeClient:
    def __init__(self):
        self.puts = []
        self.leases = []
        self.last_watcher = None
        self.watcher_args = None
        self.all_watchers = []

    def Lease(self, ttl, ID=0, new=True):
        lease = _FakeLease(ttl)
        self.leases.append(lease)
        return lease

    def put(self, key, value, lease=0, **kwargs):
        self.puts.append((key, value, lease))

    def Watcher(self, key=None, prefix=None, **kwargs):
        self.watcher_args = {"key": key, "prefix": prefix}
        self.last_watcher = _FakeWatcher()
        self.all_watchers.append(self.last_watcher)
        return self.last_watcher


class _Event:
    """Flat event shape: .key/.value/.type."""
    def __init__(self, key, value, type_):
        self.key = key
        self.value = value
        self.type = type_


class _EventType:
    def __init__(self, name):
        self.name = name


class _NestedEvent:
    """Nested event shape: .kv.key/.kv.value, .type."""
    class _KV:
        def __init__(self, key, value):
            self.key = key
            self.value = value

    def __init__(self, key, value, type_):
        self.kv = self._KV(key, value)
        self.type = type_


class TestEtcdRegisterPublish(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeClient()
        self.etcd = EtcdClient(client=self.fake, default_lease_ttl=9)

    def test_register_grants_lease_and_puts_with_lease_id(self):
        lease = self.etcd.register("svc/node-1", "10.0.0.5:8080")
        self.assertIsNotNone(lease)
        self.assertTrue(lease.granted)
        self.assertEqual(self.fake.puts, [("svc/node-1", "10.0.0.5:8080", lease.ID)])

    def test_register_uses_default_ttl(self):
        lease = self.etcd.register("k", "v")
        self.assertEqual(lease.ttl, 9)

    def test_register_explicit_ttl(self):
        lease = self.etcd.register("k", "v", ttl=30)
        self.assertEqual(lease.ttl, 30)

    def test_publish_writes_unique_key_under_topic(self):
        k1 = self.etcd.publish("events/orders", "msg-1")
        k2 = self.etcd.publish("events/orders", "msg-2")
        self.assertTrue(k1.startswith("events/orders/"))
        self.assertNotEqual(k1, k2, "each publish must be a unique key")
        self.assertEqual(len(self.fake.puts), 2)

    def test_no_client_register_returns_none(self):
        etcd = EtcdClient(client=_FakeClient())
        etcd._client = None  # force the no-client path (no real connection)
        self.assertIsNone(etcd.register("k", "v"))


class TestEtcdKeepAlive(unittest.TestCase):
    def setUp(self):
        self.etcd = EtcdClient(client=_FakeClient())

    def test_run_keepalive_refreshes_then_stops(self):
        lease = _FakeLease(ttl=9)
        # should_stop: False (sleep), False (after sleep -> refresh), True
        flags = iter([False, False, True])
        self.etcd._run_keepalive(
            lease, interval=3, should_stop=lambda: next(flags),
            sleep_func=lambda s: None,
        )
        self.assertEqual(lease.refresh_calls, 1)

    def test_run_keepalive_stops_before_refresh_when_signaled_mid_sleep(self):
        lease = _FakeLease(ttl=9)
        # False to enter loop + sleep, then True right after sleep -> no refresh
        flags = iter([False, True])
        self.etcd._run_keepalive(
            lease, interval=3, should_stop=lambda: next(flags),
            sleep_func=lambda s: None,
        )
        self.assertEqual(lease.refresh_calls, 0)

    def test_run_keepalive_tolerates_refresh_error(self):
        lease = _FakeLease(ttl=9)
        lease.refresh_should_raise = True
        # two refresh attempts, both raise, loop must survive both
        flags = iter([False, False, False, False, True])
        self.etcd._run_keepalive(
            lease, interval=1, should_stop=lambda: next(flags),
            sleep_func=lambda s: None,
        )
        self.assertEqual(lease.refresh_calls, 2)

    def test_duplicate_keepalive_is_idempotent(self):
        """keep_alive on the same lease twice must not start a second thread,
        and must return the SAME thread id (not a misleading None)."""
        import utils.etcd_client as ec
        starts = []

        def fake_start(tid, name, fn, args):
            # Mimic thread_manager: reject duplicate ids like the real one does.
            if tid in starts:
                return False
            starts.append(tid)
            return True

        orig = ec.thread_manager.start_thread
        ec.thread_manager.start_thread = fake_start
        try:
            lease = _FakeLease(ttl=9)
            tid1 = self.etcd.keep_alive(lease)
            tid2 = self.etcd.keep_alive(lease)
        finally:
            ec.thread_manager.start_thread = orig
        self.assertIsNotNone(tid1)
        self.assertEqual(tid1, tid2, "same lease returns same keepalive id")
        self.assertEqual(starts.count(tid1), 1, "thread started exactly once")
        self.assertEqual(self.etcd._keepalive_thread_ids.count(tid1), 1)


class TestEtcdSubscribe(unittest.TestCase):
    def setUp(self):
        self.fake = _FakeClient()
        self.etcd = EtcdClient(client=self.fake)

    def test_subscribe_sets_prefix_watch_and_runs_daemon(self):
        self.etcd.subscribe("events/", lambda *a: None)
        self.assertEqual(self.fake.watcher_args, {"key": "events/", "prefix": True})
        self.assertTrue(self.fake.last_watcher.ran)

    def test_subscribe_dispatches_flat_event_decoded(self):
        seen = []
        self.etcd.subscribe("events/", lambda k, v, t: seen.append((k, v, t)))
        self.fake.last_watcher.fire(_Event(b"events/1", b"hello", _EventType("PUT")))
        self.assertEqual(seen, [("events/1", "hello", "PUT")])

    def test_subscribe_dispatches_nested_event(self):
        seen = []
        self.etcd.subscribe("events/", lambda k, v, t: seen.append((k, v, t)))
        self.fake.last_watcher.fire(_NestedEvent(b"events/2", b"world", _EventType("DELETE")))
        self.assertEqual(seen, [("events/2", "world", "DELETE")])

    def test_subscribe_callback_error_is_swallowed(self):
        def boom(k, v, t):
            raise ValueError("callback blew up")
        self.etcd.subscribe("events/", boom)
        # must not raise out of the dispatcher
        self.fake.last_watcher.fire(_Event("k", "v", "PUT"))

    def test_resubscribe_same_prefix_stops_previous_watcher(self):
        """Re-subscribing a prefix must stop the previous watcher, otherwise
        its daemon thread + watch stream leak (close() only sees the last)."""
        w1 = self.etcd.subscribe("events/", lambda *a: None)
        w2 = self.etcd.subscribe("events/", lambda *a: None)
        self.assertIsNot(w1, w2)
        self.assertTrue(w1.stopped, "previous watcher must be stopped on overwrite")
        self.assertFalse(w2.stopped, "current watcher stays active")
        self.assertEqual(len(self.etcd._watchers), 1)
        self.assertIs(self.etcd._watchers["events/"], w2)

    def test_close_stops_current_watcher(self):
        w = self.etcd.subscribe("events/", lambda *a: None)
        self.etcd.close()
        self.assertTrue(w.stopped)
        self.assertEqual(len(self.etcd._watchers), 0)


class TestExtractEvent(unittest.TestCase):
    def test_flat_bytes(self):
        k, v, t = EtcdClient._extract_event(_Event(b"k", b"v", _EventType("PUT")))
        self.assertEqual((k, v, t), ("k", "v", "PUT"))

    def test_nested_bytes(self):
        k, v, t = EtcdClient._extract_event(_NestedEvent(b"k", b"v", _EventType("DELETE")))
        self.assertEqual((k, v, t), ("k", "v", "DELETE"))

    def test_str_type_without_name(self):
        k, v, t = EtcdClient._extract_event(_Event("k", "v", "PUT"))
        self.assertEqual((k, v, t), ("k", "v", "PUT"))


if __name__ == "__main__":
    unittest.main()