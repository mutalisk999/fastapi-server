#!/usr/bin/env python
# encoding: utf-8
"""Unit tests for RedisClient's multi-mode construction and shutdown.

No real Redis, Sentinel, or Cluster is required: standalone construction is
exercised against redis-py's own in-process objects (which do not connect until
a command is issued), and sentinel/cluster construction is patched so only OUR
wiring -- argument plumbing, password separation, close() dispatch, and the
degrade-don't-crash guards -- is under test, not redis-py itself.
"""
import unittest
from unittest import mock

from utils.redis_client import RedisClient, _parse_host_port_list


class TestParseHostPortList(unittest.TestCase):
    def test_none_and_empty(self):
        self.assertEqual(_parse_host_port_list(None), [])
        self.assertEqual(_parse_host_port_list(""), [])
        self.assertEqual(_parse_host_port_list("  ,  ,"), [])

    def test_single_and_multiple(self):
        self.assertEqual(_parse_host_port_list("h1:7000"), [("h1", 7000)])
        self.assertEqual(
            _parse_host_port_list("h1:7000, h2:7001 ,h3:7002"),
            [("h1", 7000), ("h2", 7001), ("h3", 7002)],
        )

    def test_missing_port_defaults_6379(self):
        self.assertEqual(_parse_host_port_list("justhost"), [("justhost", 6379)])

    def test_bracketed_ipv6_with_port(self):
        self.assertEqual(_parse_host_port_list("[::1]:6379"), [("::1", 6379)])
        self.assertEqual(
            _parse_host_port_list("[2001:db8::1]:7000"),
            [("2001:db8::1", 7000)],
        )

    def test_bracketed_ipv6_without_port_defaults_6379(self):
        self.assertEqual(_parse_host_port_list("[::1]"), [("::1", 6379)])

    def test_bracketed_ipv6_mixed_with_ipv4(self):
        self.assertEqual(
            _parse_host_port_list("[::1]:7000, 10.0.0.2:7001"),
            [("::1", 7000), ("10.0.0.2", 7001)],
        )

    def test_bare_ipv6_is_rejected(self):
        # Unbracketed IPv6 is ambiguous (rpartition would mangle it): reject.
        with self.assertRaises(ValueError):
            _parse_host_port_list("::1")
        with self.assertRaises(ValueError):
            _parse_host_port_list("2001:db8::1")

    def test_malformed_bracket_rejected(self):
        with self.assertRaises(ValueError):
            _parse_host_port_list("[::1:6379")
        with self.assertRaises(ValueError):
            _parse_host_port_list("[::1]garbage")


class TestStandaloneMode(unittest.TestCase):
    """Backward-compatible default path. redis-py objects don't connect until a
    command runs, so ping() just fails to connect and is swallowed."""

    def test_standalone_sets_client_pool(self):
        c = RedisClient(url="redis://127.0.0.1:6399/0")
        self.assertEqual(c.mode, "standalone")
        self.assertIsNotNone(c.client_pool)
        self.assertIsNotNone(c.redis_client)
        # script registered (local wrap, no I/O)
        self.assertIsNotNone(c._limit_script)

    def test_close_disconnects_pool(self):
        c = RedisClient(url="redis://127.0.0.1:6399/0")
        c.client_pool = mock.MagicMock()
        c.close()
        c.client_pool.disconnect.assert_called_once()


class TestSentinelMode(unittest.TestCase):
    def test_sentinel_wiring_and_password_separation(self):
        fake_master = mock.MagicMock()
        fake_master.register_script.return_value = object()
        fake_master.ping.side_effect = Exception("no server")  # lazy, no real conn
        fake_sentinel = mock.MagicMock()
        fake_sentinel.master_for.return_value = fake_master

        with mock.patch("redis.sentinel.Sentinel", return_value=fake_sentinel) as S:
            c = RedisClient(
                mode="sentinel",
                sentinels="s1:26379,s2:26379",
                sentinel_master="mymaster",
                password="data-pass",
                sentinel_password="sentinel-pass",
            )

        # Sentinel built with parsed node list and SEPARATE sentinel password
        args, kwargs = S.call_args
        self.assertEqual(args[0], [("s1", 26379), ("s2", 26379)])
        self.assertEqual(kwargs["sentinel_kwargs"], {"password": "sentinel-pass"})
        # master_for built with the DATA password (separate from sentinel's)
        m_args, m_kwargs = fake_sentinel.master_for.call_args
        self.assertEqual(m_args[0], "mymaster")
        self.assertEqual(m_kwargs["password"], "data-pass")
        self.assertIs(c.redis_client, fake_master)
        self.assertIsNone(c.client_pool, "sentinel mode must not set client_pool")

    def test_close_uses_client_close_when_no_pool(self):
        fake_master = mock.MagicMock()
        fake_master.register_script.return_value = object()
        fake_master.ping.side_effect = Exception("no server")
        fake_sentinel = mock.MagicMock()
        fake_sentinel.master_for.return_value = fake_master
        with mock.patch("redis.sentinel.Sentinel", return_value=fake_sentinel):
            c = RedisClient(mode="sentinel", sentinels="s1:26379",
                            sentinel_master="mymaster")
        c.close()
        fake_master.close.assert_called_once()


class TestClusterMode(unittest.TestCase):
    def test_cluster_wiring(self):
        fake_cluster = mock.MagicMock()
        fake_cluster.register_script.return_value = object()
        fake_cluster.ping.side_effect = Exception("no server")

        # ClusterNode is imported inside the method from redis.cluster
        with mock.patch("redis.cluster.RedisCluster", return_value=fake_cluster) as RC, \
             mock.patch("redis.cluster.ClusterNode", side_effect=lambda h, p: (h, p)):
            c = RedisClient(
                mode="cluster",
                cluster_nodes="n1:7000,n2:7001",
                password="cluster-pass",
            )

        _, kwargs = RC.call_args
        self.assertEqual(kwargs["startup_nodes"], [("n1", 7000), ("n2", 7001)])
        self.assertEqual(kwargs["password"], "cluster-pass")
        self.assertIs(c.redis_client, fake_cluster)
        self.assertIsNone(c.client_pool, "cluster mode must not set client_pool")


class TestDegradeDontCrash(unittest.TestCase):
    def test_construction_failure_leaves_client_none(self):
        with mock.patch("redis.sentinel.Sentinel", side_effect=Exception("boom")):
            c = RedisClient(mode="sentinel", sentinels="s1:26379",
                            sentinel_master="m")
        self.assertIsNone(c.redis_client)
        self.assertIsNone(c._limit_script)
        # close() must be safe even when everything is None
        c.close()

    def test_ensure_connection_raises_when_client_none(self):
        with mock.patch("redis.sentinel.Sentinel", side_effect=Exception("boom")):
            c = RedisClient(mode="sentinel", sentinels="s1:26379",
                            sentinel_master="m")
        with self.assertRaises(ConnectionError):
            c._ensure_connection()

    def test_incr_with_expire_raises_when_script_none(self):
        with mock.patch("redis.sentinel.Sentinel", side_effect=Exception("boom")):
            c = RedisClient(mode="sentinel", sentinels="s1:26379",
                            sentinel_master="m")
        # _ensure_connection raises first (client is None) -> still an error,
        # which is what rate_limit relies on to fall back to in-memory.
        with self.assertRaises(Exception):
            c.incr_with_expire("k", 60)

    def test_get_returns_none_when_client_none(self):
        with mock.patch("redis.sentinel.Sentinel", side_effect=Exception("boom")):
            c = RedisClient(mode="sentinel", sentinels="s1:26379",
                            sentinel_master="m")
        self.assertIsNone(c.get("k"))


if __name__ == "__main__":
    unittest.main()