#!/usr/bin/env python
# encoding: utf-8
"""Tests for rate limiting on the auth endpoints and client-IP extraction.

The auth endpoints are rate-limited per client IP (in-memory fallback in
tests, since Application.redis_client is None when no app is built):
- /auth/login    5 per 60s  (tightest — credential brute-force surface)
- /auth/refresh 10 per 60s  (accepts a token in the body: brute-forceable)
- /auth/logout  10 per 60s

The per-decorator in-memory bucket is exposed as `wrapper._rate_limit_store`;
setUp clears each endpoint's bucket, so these tests no longer depend on being
the process's only callers of these endpoints.

TestAuthRateLimiting needs fastapi.testclient (httpx2) and is skipped where it
is absent; TestClientIpExtraction is pure-unit and always runs.
"""
import unittest

from fastapi import FastAPI

try:
    from fastapi.testclient import TestClient
    _HAS_TESTCLIENT = True
except RuntimeError:
    # starlette >= 1.x needs the httpx2 package for TestClient; when absent
    # (e.g. the locked Pipenv venv, which intentionally ships no test HTTP
    # deps) skip those tests instead of failing collection.
    _HAS_TESTCLIENT = False

from controller.auth_controller import auth_router, login, refresh_token, logout
from utils.authentication import auth_handler
from utils.rate_limit import _client_ip

LOGIN_LIMIT = 5
AUTH_LIMIT = 10  # refresh + logout


class _FakeClient:
    def __init__(self, host):
        self.host = host


class _FakeRequest:
    """Minimal stand-in for starlette.Request for _client_ip unit tests."""
    def __init__(self, xff=None, client_host="10.0.0.1"):
        self.headers = {}
        if xff is not None:
            self.headers["x-forwarded-for"] = xff
        self.client = _FakeClient(client_host) if client_host else None


class TestClientIpExtraction(unittest.TestCase):
    def test_zero_hops_ignores_forwarded_for(self):
        """Directly exposed: XFF is attacker-controlled and must be ignored."""
        req = _FakeRequest(xff="1.2.3.4", client_host="10.0.0.1")
        self.assertEqual(_client_ip(req, 0), "10.0.0.1")

    def test_zero_hops_no_client_is_unknown(self):
        req = _FakeRequest(client_host=None)
        self.assertEqual(_client_ip(req, 0), "unknown")

    def test_one_hop_takes_last_forwarded_entry(self):
        req = _FakeRequest(xff="203.0.113.7", client_host="10.0.0.1")
        self.assertEqual(_client_ip(req, 1), "203.0.113.7")

    def test_one_hop_ignores_forged_prefix(self):
        # attacker forges "9.9.9.9"; the one trusted proxy appends the truth
        req = _FakeRequest(xff="9.9.9.9, 203.0.113.7", client_host="10.0.0.1")
        self.assertEqual(_client_ip(req, 1), "203.0.113.7")

    def test_two_hops_takes_second_from_right(self):
        req = _FakeRequest(xff="203.0.113.7, 198.51.100.2", client_host="10.0.0.1")
        self.assertEqual(_client_ip(req, 2), "203.0.113.7")

    def test_more_hops_than_entries_clamps_to_leftmost(self):
        req = _FakeRequest(xff="203.0.113.7", client_host="10.0.0.1")
        self.assertEqual(_client_ip(req, 3), "203.0.113.7")

    def test_hops_set_but_header_missing_falls_back_to_peer(self):
        req = _FakeRequest(xff=None, client_host="10.0.0.1")
        self.assertEqual(_client_ip(req, 1), "10.0.0.1")


@unittest.skipUnless(_HAS_TESTCLIENT, "fastapi.testclient unavailable (install httpx2)")
class TestAuthRateLimiting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        auth_handler.initialize("rate_limit_test_secret_" + "0" * 16)
        cls.app = FastAPI()
        cls.app.include_router(auth_router, prefix="/auth")
        cls.client = TestClient(cls.app)

    def setUp(self):
        # Clear each endpoint's in-memory bucket so counters don't carry across
        # tests (removes the old "only caller in the suite" contract).
        for fn in (login, refresh_token, logout):
            store = getattr(fn, "_rate_limit_store", None)
            if store is not None:
                store.clear()

    def test_login_rate_limited(self):
        statuses = [
            self.client.post(
                "/auth/login", json={"username": "admin", "password": "wrong"}
            ).status_code
            for _ in range(LOGIN_LIMIT + 2)
        ]
        self.assertEqual(statuses[:LOGIN_LIMIT], [401] * LOGIN_LIMIT)
        self.assertEqual(
            statuses[LOGIN_LIMIT:],
            [429] * 2,
            f"expected 429 after {LOGIN_LIMIT} attempts, got {statuses}",
        )

    def test_refresh_rate_limited(self):
        statuses = [
            self.client.post(
                "/auth/refresh", json={"token": "not-a-valid-token"}
            ).status_code
            for _ in range(AUTH_LIMIT + 2)
        ]
        self.assertEqual(statuses[:AUTH_LIMIT], [401] * AUTH_LIMIT)
        self.assertEqual(statuses[AUTH_LIMIT:], [429] * 2)

    def test_logout_rate_limited(self):
        statuses = [
            self.client.post("/auth/logout").status_code
            for _ in range(AUTH_LIMIT + 2)
        ]
        self.assertEqual(statuses[:AUTH_LIMIT], [401] * AUTH_LIMIT)
        self.assertEqual(statuses[AUTH_LIMIT:], [429] * 2)


if __name__ == "__main__":
    unittest.main()
