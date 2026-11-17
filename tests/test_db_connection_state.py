#!/usr/bin/env python
# encoding: utf-8
"""Tests for the contextvars-backed connection state and the reconnect mixin.

These cover the merge's core DB plumbing: ContextVarConnectionState (the
replacement for peewee's thread-local state) and ReconnectMixinNew's
reconnect-eligibility rules (reconnectable-error matching, the
mid-transaction guard, and the single retry).
"""
import asyncio
import threading
import unittest
from unittest import mock

import peewee

from database import ContextVarConnectionState, _ContextStateData
from database.connector import ReconnectSqliteDatabase


class TestContextStateData(unittest.TestCase):
    def test_initial_state_is_closed(self):
        data = _ContextStateData()
        self.assertTrue(data.closed)
        self.assertIsNone(data.conn)
        self.assertEqual(data.transactions, [])
        # peewee >= 4.4 reads commit_callbacks on every commit/rollback;
        # a missing attribute broke atomic() entirely (regression guard)
        self.assertEqual(data.commit_callbacks, [])

    def test_set_connection_marks_open_and_reset_closes(self):
        data = _ContextStateData()
        data.set_connection(object())
        self.assertFalse(data.closed)
        data.reset()
        self.assertTrue(data.closed)
        self.assertIsNone(data.conn)


class TestContextVarConnectionState(unittest.TestCase):
    """Note: peewee's Database.is_closed() reads ``state.closed`` — the state
    object itself exposes fields, not methods."""

    def test_fresh_context_does_not_inherit_connection(self):
        """A brand-new context (each asyncio.run(), each new request task)
        starts with no connection of its own."""
        state = ContextVarConnectionState()

        async def main():
            state.set_connection("conn-a")
            self.assertFalse(state.closed)

        asyncio.run(main())
        # A subsequent, unrelated context sees nothing
        fresh_closed = asyncio.run(_read_closed(state))
        self.assertTrue(fresh_closed, "fresh context must not inherit connection")

    def test_copied_context_shares_connection_object(self):
        """Contexts COPIED from a parent (asyncio.to_thread / anyio
        run_in_threadpool pattern) share the SAME state data by reference —
        the worker thread sees the parent's connection. This is the core
        invariant that makes get_db teardown work across threads."""
        state = ContextVarConnectionState()

        async def main():
            state.set_connection("conn-a")
            seen = await asyncio.to_thread(
                lambda: (state.closed, state.conn)
            )
            return seen

        closed, conn = asyncio.run(main())
        self.assertFalse(closed, "copied context must share parent's open state")
        self.assertEqual(conn, "conn-a")

    def test_reset_in_empty_context_leaves_parent_open(self):
        """A thread started WITHOUT a context copy (plain threading.Thread,
        e.g. background task threads) gets its own empty state; resetting it
        must not touch the parent context's connection."""
        state = ContextVarConnectionState()
        worker_result = {}

        def worker():
            worker_result["closed_before_reset"] = state.closed
            state.reset()
            worker_result["closed_after_reset"] = state.closed

        async def main():
            state.set_connection("conn-1")
            await asyncio.get_running_loop().run_in_executor(None, worker)
            return state.closed

        parent_closed = asyncio.run(main())
        self.assertTrue(
            worker_result["closed_before_reset"],
            "empty-context thread starts closed",
        )
        self.assertTrue(worker_result["closed_after_reset"])
        self.assertFalse(parent_closed, "parent state must be untouched")

    def test_attribute_passthrough_setattr_getattr(self):
        state = ContextVarConnectionState()

        async def main():
            state.transactions.append("tx1")
            state.closed = False
            return state.transactions, state.closed

        txs, closed = asyncio.run(main())
        self.assertEqual(txs, ["tx1"])
        self.assertFalse(closed)


async def _read_closed(state):
    return state.closed


class TestReconnectMixinNew(unittest.TestCase):
    """Exercise execute_sql reconnect rules against a real in-memory SQLite DB.

    We patch peewee.Database.execute_sql (the base, called via
    super(ReconnectMixin, self)) with a fake that raises the given exception
    on the first invocation of the target statement and succeeds on retry;
    non-target statements (BEGIN/COMMIT/ROLLBACK from atomic()) pass through
    to the real implementation.
    """

    TARGET = "SELECT 1"

    def setUp(self):
        self.db = ReconnectSqliteDatabase(":memory:")
        self.db.connect()

    def tearDown(self):
        if not self.db.is_closed():
            self.db.close()

    def _patch_execute(self, exc):
        """Return (patcher, calls). The fake raises `exc` on the first TARGET
        call, returns "ok" on a second TARGET call, and passes everything
        else through to the real Database.execute_sql."""
        calls = []
        real = peewee.Database.execute_sql

        def fake(self_db, sql, params=None, *args, **kwargs):
            calls.append(sql)
            if sql == self.TARGET:
                if calls.count(self.TARGET) == 1:
                    raise exc
                return "ok"
            return real(self_db, sql, params, *args, **kwargs)

        patcher = mock.patch.object(peewee.Database, "execute_sql", fake)
        return patcher, calls

    def test_reconnectable_error_retries_statement(self):
        """OperationalError with a known fragment (2006) outside a
        transaction: close+connect, then retry the statement once."""
        exc = peewee.OperationalError(2006, "MySQL server has gone away")
        patcher, calls = self._patch_execute(exc)
        with patcher:
            result = self.db.execute_sql(self.TARGET)
        self.assertEqual(result, "ok")
        self.assertEqual(
            calls.count(self.TARGET), 2, "statement retried exactly once"
        )
        self.assertFalse(self.db.is_closed(), "connection open after reconnect")

    def test_non_matching_fragment_is_not_reconnectable(self):
        """OperationalError whose message matches no known fragment (e.g.
        1045 access denied): re-raised, no retry."""
        exc = peewee.OperationalError(1045, "Access denied for user")
        patcher, calls = self._patch_execute(exc)
        with patcher:
            with self.assertRaises(peewee.OperationalError):
                self.db.execute_sql(self.TARGET)
        self.assertEqual(calls.count(self.TARGET), 1, "no retry attempted")

    def test_non_reconnectable_error_class_reraised(self):
        """DataError is neither in _reconnect_errors nor InterfaceError."""
        exc = peewee.DataError("bad value")
        patcher, calls = self._patch_execute(exc)
        with patcher:
            with self.assertRaises(peewee.DataError):
                self.db.execute_sql(self.TARGET)
        self.assertEqual(calls.count(self.TARGET), 1)

    def test_interface_error_is_always_reconnectable(self):
        """InterfaceError matches no fragment but must reconnect anyway."""
        exc = peewee.InterfaceError("cursor closed")
        patcher, calls = self._patch_execute(exc)
        with patcher:
            result = self.db.execute_sql(self.TARGET)
        self.assertEqual(result, "ok")
        self.assertEqual(calls.count(self.TARGET), 2)

    def test_no_reconnect_inside_open_transaction(self):
        """A reconnectable failure mid-transaction must re-raise the ORIGINAL
        error WITHOUT closing/reopening (replaying outside the transaction
        would drop or duplicate the transaction's writes)."""
        exc = peewee.OperationalError(2006, "MySQL server has gone away")
        patcher, calls = self._patch_execute(exc)
        with patcher:
            with self.assertRaises(peewee.OperationalError) as ctx:
                with self.db.atomic():
                    self.db.execute_sql(self.TARGET)
        self.assertIs(ctx.exception, exc, "original error surfaced, not a new one")
        self.assertEqual(calls.count(self.TARGET), 1, "no retry inside transaction")
        self.assertFalse(self.db.is_closed(), "atomic() rollback kept it open")


if __name__ == "__main__":
    unittest.main()
