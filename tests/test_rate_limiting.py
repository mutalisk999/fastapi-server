#!/usr/bin/env python
# encoding: utf-8
"""Tests for rate limiting on the auth endpoints.

All three auth endpoints are rate-limited per client IP (in-memory fallback
in tests, since Application.redis_client is None when no app is built):
- /auth/login    5 per 60s  (tightest — credential brute-force surface)
- /auth/refresh 10 per 60s  (accepts a token in the body: brute-forceable)
- /auth/logout  10 per 60s

NOTE: the in-memory fallback store lives in each decorator closure, so
counters persist for the process lifetime — these tests must stay the ONLY
callers of these endpoints in the suite, and stay under their own limits
plus one.
"""
import unittest

from fastapi import FastAPI

try:
    from fastapi.testclient import TestClient
    _HAS_TESTCLIENT = True
except RuntimeError:
    # starlette >= 1.x needs the httpx2 package for TestClient; when absent
    # (e.g. the locked Pipenv venv, which intentionally ships no test HTTP
    # deps) skip these tests instead of failing collection.
    _HAS_TESTCLIENT = False

from controller.auth_controller import auth_router
from utils.authentication import auth_handler

LOGIN_LIMIT = 5
AUTH_LIMIT = 10  # refresh + logout


@unittest.skipUnless(_HAS_TESTCLIENT, "fastapi.testclient unavailable (install httpx2)")
class TestAuthRateLimiting(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        auth_handler.initialize("rate_limit_test_secret_" + "0" * 16)
        cls.app = FastAPI()
        cls.app.include_router(auth_router, prefix="/auth")
        cls.client = TestClient(cls.app)

    def test_login_rate_limited(self):
        statuses = [
            self.client.post(
                "/auth/login", json={"username": "admin", "password": "wrong"}
            ).status_code
            for _ in range(LOGIN_LIMIT + 2)
        ]
        # Under the limit: authentication failures (401)
        self.assertEqual(statuses[:LOGIN_LIMIT], [401] * LOGIN_LIMIT)
        # Over the limit: throttled before hitting the auth logic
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
        # No Authorization header: 401 under the limit, 429 over it
        statuses = [
            self.client.post("/auth/logout").status_code
            for _ in range(AUTH_LIMIT + 2)
        ]
        self.assertEqual(statuses[:AUTH_LIMIT], [401] * AUTH_LIMIT)
        self.assertEqual(statuses[AUTH_LIMIT:], [429] * 2)


if __name__ == "__main__":
    unittest.main()
