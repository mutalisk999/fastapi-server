#!/usr/bin/env python
# encoding: utf-8

from peewee import InterfaceError  # type: ignore
from peewee import SqliteDatabase, MySQLDatabase, PostgresqlDatabase
from playhouse.shortcuts import ReconnectMixin  # type: ignore
from playhouse.pool import (
    PooledSqliteDatabase,
    PooledMySQLDatabase,
    PooledPostgresqlDatabase,
)


class ReconnectMixinNew(ReconnectMixin):
    # *args/**kwargs passthrough: peewee's execute_sql signature varies across
    # versions (older 4.x is (sql, params); newer releases add `commit`).
    # Forwarding extras keeps this override compatible with either signature.
    def execute_sql(self, sql, params=None, *args, **kwargs):
        try:
            return super(ReconnectMixin, self).execute_sql(
                sql, params, *args, **kwargs
            )
        except Exception as exc:
            # Never reconnect silently inside an open transaction: close()
            # is forbidden mid-transaction and replaying this statement on a
            # fresh connection would drop the surrounding transaction's other
            # writes. Surface the original error so the caller rolls back.
            if self.in_transaction():
                raise exc

            exc_class = type(exc)
            if (
                exc_class not in self._reconnect_errors
                and exc_class is not InterfaceError
            ):
                raise exc

            if exc_class in self._reconnect_errors:
                exc_repr = str(exc).lower()
                for err_fragment in self._reconnect_errors[exc_class]:
                    if err_fragment in exc_repr:
                        break
                else:
                    raise exc

            if not self.is_closed():
                self.close()
                self.connect()

            return super(ReconnectMixin, self).execute_sql(
                sql, params, *args, **kwargs
            )


class ReconnectSqliteDatabase(ReconnectMixinNew, SqliteDatabase):
    pass


class ReconnectPooledSqliteDatabase(ReconnectMixinNew, PooledSqliteDatabase):
    pass


class ReconnectMySQLDatabase(ReconnectMixinNew, MySQLDatabase):
    pass


class ReconnectPooledMySQLDatabase(ReconnectMixinNew, PooledMySQLDatabase):
    pass


class ReconnectPostgresqlDatabase(ReconnectMixinNew, PostgresqlDatabase):
    pass


class ReconnectPooledPostgresqlDatabase(ReconnectMixinNew, PooledPostgresqlDatabase):
    pass
