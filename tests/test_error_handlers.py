#!/usr/bin/env python
# encoding: utf-8
"""Regression tests for the error-handling layers in app.py.

Two mechanisms protect 500s in production:

1. http_exception_logger_handler — an app.exception_handler for
   HTTPException. Must be a HANDLER (not a middleware branch): Starlette's
   ExceptionMiddleware sits inside all user middleware and converts
   HTTPException to a response before user middleware can see it, so a
   middleware `except HTTPException` is dead code (this was a real bug).
   It logs HTTPException(>=500) with the ORIGINAL cause (exc.__context__)
   and defers the response to FastAPI's default handler (identical body).

2. error_handler_middleware — catches non-HTTP exceptions that escape
   ExceptionMiddleware and returns a generic 500 (never leaking internals).
"""
import logging
import unittest

from fastapi import FastAPI, HTTPException

try:
    from fastapi.testclient import TestClient
    _HAS_TESTCLIENT = True
except RuntimeError:
    # starlette >= 1.x needs the httpx2 package for TestClient; when absent
    # (e.g. the locked Pipenv venv, which intentionally ships no test HTTP
    # deps) skip these tests instead of failing collection.
    _HAS_TESTCLIENT = False

import app as app_module


class _LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


@unittest.skipUnless(_HAS_TESTCLIENT, "fastapi.testclient unavailable (install httpx2)")
class TestHttpExceptionLoggerHandler(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.exception_handler(HTTPException)(
            app_module.http_exception_logger_handler
        )

        @self.app.get("/converted-500")
        async def converted_500():
            try:
                raise ValueError("original cause")
            except ValueError as e:
                raise HTTPException(status_code=500, detail="boom")

        @self.app.get("/plain-404")
        async def plain_404():
            raise HTTPException(status_code=404, detail="missing")

        @self.app.get("/plain-500")
        async def plain_500():
            # HTTPException raised WITHOUT a cause: no original traceback to
            # recover; must still log and respond correctly.
            raise HTTPException(status_code=500, detail="direct 500")

        self.capture = _LogCapture()
        self.logger = logging.getLogger("app")
        self.old_level = self.logger.level
        self.logger.addHandler(self.capture)
        self.logger.setLevel(logging.DEBUG)
        self.client = TestClient(self.app)

    def tearDown(self):
        self.logger.removeHandler(self.capture)
        self.logger.setLevel(self.old_level)

    def _error_records(self):
        return [r for r in self.capture.records if r.levelno >= logging.ERROR]

    def test_converted_500_logged_with_original_cause(self):
        resp = self.client.get("/converted-500")
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json(), {"detail": "boom"})
        errors = self._error_records()
        self.assertEqual(len(errors), 1, "exactly one error log for the 500")
        record = errors[0]
        self.assertIn("-> 500: boom", record.getMessage())
        # exc_info must carry the ORIGINAL ValueError, not be None
        self.assertIsNotNone(record.exc_info)
        self.assertIsInstance(record.exc_info[1], ValueError)
        self.assertEqual(str(record.exc_info[1]), "original cause")

    def test_direct_500_without_cause_still_logged(self):
        resp = self.client.get("/plain-500")
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json(), {"detail": "direct 500"})
        self.assertEqual(len(self._error_records()), 1)

    def test_4xx_not_logged(self):
        resp = self.client.get("/plain-404")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json(), {"detail": "missing"})
        self.assertEqual(
            self._error_records(), [], "client errors must not be logged"
        )

    def test_response_matches_fastapi_default(self):
        """Responses must be byte-identical to FastAPI's default handler —
        the logger only adds logging, never changes behavior."""
        stripped = FastAPI()

        @stripped.get("/plain-404")
        async def plain_404():
            raise HTTPException(status_code=404, detail="missing")

        base = TestClient(stripped).get("/plain-404")
        ours = self.client.get("/plain-404")
        self.assertEqual(base.status_code, ours.status_code)
        self.assertEqual(base.content, ours.content)
        self.assertEqual(base.headers.get("content-type"), ours.headers.get("content-type"))


@unittest.skipUnless(_HAS_TESTCLIENT, "fastapi.testclient unavailable (install httpx2)")
class TestErrorHandlerMiddleware(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI(lifespan=app_module.lifespan)
        self.app.middleware("http")(app_module.error_handler_middleware)

        @self.app.get("/unexpected")
        async def unexpected():
            raise RuntimeError("secret internals: DB_PASSWORD=hunter2")

        self.capture = _LogCapture()
        self.logger = logging.getLogger("app")
        self.old_level = self.logger.level
        self.logger.addHandler(self.capture)
        self.logger.setLevel(logging.DEBUG)
        # raise_server_exceptions=False: let the middleware handle it, as a
        # real server would
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def tearDown(self):
        self.logger.removeHandler(self.capture)
        self.logger.setLevel(self.old_level)

    def test_unexpected_exception_returns_generic_500(self):
        resp = self.client.get("/unexpected")
        self.assertEqual(resp.status_code, 500)
        self.assertEqual(resp.json(), {"detail": "Internal server error"})
        # Internals must never leak into the response body
        self.assertNotIn("hunter2", resp.text)

    def test_unexpected_exception_logged_with_traceback(self):
        self.client.get("/unexpected")
        errors = [r for r in self.capture.records if r.levelno >= logging.ERROR]
        self.assertEqual(len(errors), 1)
        record = errors[0]
        self.assertIn("Unhandled exception on GET /unexpected", record.getMessage())
        self.assertIsNotNone(record.exc_info, "traceback must be preserved")
        self.assertIsInstance(record.exc_info[1], RuntimeError)


if __name__ == "__main__":
    unittest.main()
