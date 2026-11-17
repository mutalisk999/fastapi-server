#!/usr/bin/env python
# encoding: utf-8

import contextvars

from peewee import *
from utils.logger import logger

database_proxy = DatabaseProxy()


class UnknownField(object):
    def __init__(self, *_, **__): pass


class BaseModel(Model):
    class Meta:
        database = database_proxy


class _ContextStateData(object):
    """Per-context mutable connection state (mirrors peewee._ConnectionState fields)."""

    __slots__ = ("closed", "conn", "ctx", "transactions", "commit_callbacks")

    def __init__(self):
        self.closed = True
        self.conn = None
        self.ctx = []
        self.transactions = []
        # peewee >= 4.4 reads state.commit_callbacks on EVERY transaction
        # commit/rollback (Database._run_commit_callbacks); a missing
        # attribute turned every atomic() block into an AttributeError 500.
        # Harmless (unused) on peewee < 4.4.
        self.commit_callbacks = []

    def reset(self):
        self.closed = True
        self.conn = None
        self.ctx = []
        self.transactions = []
        self.commit_callbacks = []

    def set_connection(self, conn):
        self.conn = conn
        self.closed = False
        self.ctx = []
        self.transactions = []
        self.commit_callbacks = []


class ContextVarConnectionState(object):
    """Peewee connection state keyed by async context (contextvars) instead of OS thread.

    Replaces peewee's default thread-local ``_ConnectionLocal`` state. Each
    async context (one HTTP request task) lazily gets its own
    ``_ContextStateData``; contexts copied by anyio's ``run_in_threadpool``
    share the SAME data object by reference, so:

    - a connection opened in the request's async dependency is visible to the
      sync handler running on any worker thread;
    - closing it from the dependency teardown deterministically returns it to
      the pool, no matter which threads were involved in between.

    This matters because FastAPI dispatches sync dependency enter, sync
    handler and sync dependency exit as three separate threadpool calls that
    may land on different worker threads (which anyio reaps after 10s idle) —
    with thread-local state the teardown's close() would miss the handler's
    connection and permanently leak a pool slot.

    Background threads each run in their own (empty) context, so their
    explicit connect()/close() per loop iteration keeps working unchanged.
    """

    def __init__(self, **kwargs):
        super().__setattr__("_var", contextvars.ContextVar("peewee_conn_state"))
        super().__init__(**kwargs)

    def _data(self) -> _ContextStateData:
        data = self._var.get(None)
        if data is None:
            data = _ContextStateData()
            self._var.set(data)
        return data

    def __getattr__(self, name):
        return getattr(self._data(), name)

    def __setattr__(self, name, value):
        setattr(self._data(), name, value)

    # peewee._ConnectionState interface
    def reset(self):
        self._data().reset()

    def set_connection(self, conn):
        self._data().set_connection(conn)


def shutdown_database():
    """Close every connection owned by the database at process shutdown.

    For playhouse pooled databases close_all() closes both idle and in-use
    connections; for a plain database it falls back to closing this thread's
    connection.
    """
    db_obj = getattr(database_proxy, "obj", None)
    if db_obj is None:
        return
    if hasattr(db_obj, "close_all"):  # playhouse PooledDatabase
        db_obj.close_all()
    elif not db_obj.is_closed():
        db_obj.close()
