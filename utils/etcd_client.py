#!/usr/bin/env python
# encoding: utf-8
"""Synchronous etcd client wrapper (etcd3-py, HTTP gateway -- no grpcio).

Provides the four operations requested for the consistency component:

  register(key, value, ttl)  -> grant a lease and put a lease-bound key
  keep_alive(lease)          -> refresh the lease from a background NamedThread
  publish(topic, value, ttl) -> write a unique lease-bound key under a prefix
  subscribe(prefix, cb)      -> watch a prefix and dispatch events to cb

Design choices (see review discussion):
  * Synchronous, matching utils/redis_client.py and peewee -- etcd keepalive
    and watch are long-lived BACKGROUND streams, not request-path work, so the
    async event loop buys nothing here.
  * KeepAlive and Subscribe run on the project's existing NamedThread /
    thread_manager machinery (daemon threads, should_stop() polling, graceful
    shutdown via Application.global_stop + stop_all_threads()).
  * etcd has no native pub/sub: publish == write a lease-bound key, subscribe
    == watch a prefix and invoke a callback on each event.

etcd3 is imported lazily (only when actually connecting) so this module can be
imported -- and fake-client unit-tested -- in environments without the package.

NOT verified against a live etcd here: the exact attribute shape of the event
object passed to Watcher.onEvent callbacks. _extract_event() handles both the
flat (.key/.value/.type) and nested (.kv.key/.kv.value) shapes defensively;
confirm against a real etcd when wiring this up end to end.
"""
import time
from uuid import uuid4
from typing import Any, Callable, Optional, Tuple

from utils.logger import logger
from thread_task import thread_manager


class EtcdClient(object):
    def __init__(self, host: str = "127.0.0.1", port: int = 2379,
                 protocol: str = "http", username: Optional[str] = None,
                 password: Optional[str] = None, timeout: Optional[int] = None,
                 default_lease_ttl: int = 10, client: Any = None):
        """Build (or accept) an etcd client.

        `client` lets tests inject a fake implementing Lease()/put()/Watcher();
        when None, an etcd3.Client is constructed lazily.
        """
        self.host = host
        self.port = port
        self.protocol = protocol
        self.username = username
        self.password = password
        self.timeout = timeout
        self.default_lease_ttl = default_lease_ttl
        self._client = client
        self._connected = client is not None
        self._watchers: dict = {}   # prefix -> Watcher
        self._keepalive_thread_ids: list = []
        if client is None:
            self._connect()

    def _connect(self):
        """Lazily construct the underlying etcd3 client. Never raises: a down
        etcd at startup must not crash the app (mirrors RedisClient)."""
        try:
            import etcd3  # lazy: only needed for a real connection
            self._client = etcd3.Client(
                host=self.host, port=self.port, protocol=self.protocol,
                username=self.username or None, password=self.password or None,
                timeout=self.timeout,
            )
            self._connected = True
            logger.info("Etcd client initialized (%s://%s:%s)",
                        self.protocol, self.host, self.port)
        except Exception as e:
            self._connected = False
            logger.warning(
                f"Etcd not available at init ({type(e).__name__}: {e}); "
                f"operations will no-op until it recovers."
            )

    # ------------------------------------------------------------------ core

    def register(self, key: str, value: str, ttl: Optional[int] = None):
        """Grant a lease and put a lease-bound key.

        Returns the lease (whose .ID is needed for keep_alive) or None on
        failure. NOTE: this does NOT keep the lease alive — the key expires
        `ttl` seconds after the last refresh. For a durable registration the
        caller MUST pass the returned lease to keep_alive(); otherwise the key
        vanishes when the lease's TTL elapses.
        """
        if not self._client:
            logger.error("Etcd register skipped: no client")
            return None
        ttl = ttl or self.default_lease_ttl
        try:
            lease = self._client.Lease(ttl)
            lease.grant()
            self._client.put(key, value, lease=lease.ID)
            logger.info(f"Etcd registered key={key} ttl={ttl} lease={lease.ID}")
            return lease
        except Exception as e:
            logger.error(f"Etcd register failed for key={key} "
                         f"({type(e).__name__}: {e})")
            return None

    def publish(self, topic: str, value: str, ttl: Optional[int] = None):
        """Emit a message: write a UNIQUE lease-bound key under `topic` so
        concurrent messages do not overwrite each other. The key expires with
        its lease (ephemeral). Returns the written key, or None on failure."""
        if not self._client:
            logger.error("Etcd publish skipped: no client")
            return None
        ttl = ttl or self.default_lease_ttl
        key = f"{topic.rstrip('/')}/{uuid4().hex}"
        try:
            lease = self._client.Lease(ttl)
            lease.grant()
            self._client.put(key, value, lease=lease.ID)
            return key
        except Exception as e:
            logger.error(f"Etcd publish failed for topic={topic} "
                         f"({type(e).__name__}: {e})")
            return None

    def keep_alive(self, lease, interval: Optional[int] = None):
        """Keep `lease` alive by refreshing it from a background NamedThread.

        interval defaults to lease_ttl // 3 (min 1s). Returns the thread id (so
        it can be stopped individually) or None on failure.
        """
        if lease is None:
            logger.error("Etcd keep_alive skipped: lease is None")
            return None
        ttl = getattr(lease, "ttl", self.default_lease_ttl)
        if interval is None:
            interval = max(1, int(ttl) // 3)
        thread_id = f"etcd_keepalive_{getattr(lease, 'ID', id(lease))}"
        # Already keeping this lease alive: start_thread would reject the
        # duplicate id and return False. Treat that as success (the keepalive
        # IS running) and return the existing id, instead of a misleading None
        # that looks like a failure to the caller.
        if thread_id in self._keepalive_thread_ids:
            logger.info(f"Etcd lease {getattr(lease, 'ID', '?')} is already "
                        f"being kept alive (thread {thread_id})")
            return thread_id
        ok = thread_manager.start_thread(
            thread_id,
            f"etcd-keepalive-{getattr(lease, 'ID', '?')}",
            self._keepalive_thread_entry,
            (lease, interval),
        )
        if not ok:
            return None
        self._keepalive_thread_ids.append(thread_id)
        return thread_id

    def subscribe(self, prefix: str, callback: Callable[[str, Any, Optional[str]], None]):
        """Watch `prefix` and invoke callback(key, value, event_type) for each
        event. Runs on the Watcher's own daemon thread. Returns the Watcher or
        None on failure."""
        if not self._client:
            logger.error("Etcd subscribe skipped: no client")
            return None
        try:
            watcher = self._client.Watcher(key=prefix, prefix=True)

            def _dispatch(event):
                try:
                    key, value, etype = self._extract_event(event)
                    callback(key, value, etype)
                except Exception as e:
                    logger.error(f"Etcd subscribe callback error on prefix="
                                 f"{prefix} ({type(e).__name__}: {e})")

            watcher.onEvent(_dispatch)
            watcher.runDaemon()
            # Stop any existing watcher on this prefix before overwriting it in
            # the dict, otherwise its daemon thread + watch stream leak forever
            # (close() only ever sees the LAST watcher stored per prefix).
            old = self._watchers.get(prefix)
            if old is not None:
                try:
                    old.stop()
                except Exception as e:
                    logger.error(f"Etcd stop previous watcher failed for "
                                 f"prefix={prefix} ({type(e).__name__}: {e})")
            self._watchers[prefix] = watcher
            logger.info(f"Etcd subscribed to prefix={prefix}")
            return watcher
        except Exception as e:
            logger.error(f"Etcd subscribe failed for prefix={prefix} "
                         f"({type(e).__name__}: {e})")
            return None

    def revoke(self, lease) -> bool:
        """Best-effort lease revoke (removes its keys immediately)."""
        if lease is None:
            return False
        try:
            lease.revoke()
            return True
        except Exception as e:
            logger.error(f"Etcd lease revoke failed ({type(e).__name__}: {e})")
            return False

    def close(self):
        """Stop watchers and keepalive threads. Safe to call multiple times.
        Keepalive threads are also covered by thread_manager.stop_all_threads()
        at app shutdown; stopping them here as well is idempotent."""
        for prefix, watcher in list(self._watchers.items()):
            try:
                watcher.stop()
            except Exception as e:
                logger.error(f"Etcd watcher stop failed for prefix={prefix} "
                             f"({type(e).__name__}: {e})")
        self._watchers.clear()
        for thread_id in list(self._keepalive_thread_ids):
            try:
                thread_manager.stop_thread(thread_id)
            except Exception as e:
                logger.error(f"Etcd keepalive thread stop failed id={thread_id} "
                             f"({type(e).__name__}: {e})")
        self._keepalive_thread_ids.clear()

    # ------------------------------------------------------- internals (unit-tested)

    def _keepalive_thread_entry(self, args, thread):
        """NamedThread entry: thread_manager calls function(args, thread)."""
        lease, interval = args
        self._run_keepalive(lease, interval, thread.should_stop)

    def _run_keepalive(self, lease, interval, should_stop,
                       sleep_func=time.sleep):
        """Refresh `lease` every `interval` seconds until should_stop().

        Factored out (sleep injected) so it is unit-testable without real time
        or threads. A failed refresh is logged but does not kill the loop: a
        transient etcd blip should not permanently stop keepalive.
        """
        while not should_stop():
            sleep_func(interval)
            if should_stop():
                break
            try:
                lease.refresh()
                logger.debug(f"Etcd lease {getattr(lease, 'ID', '?')} refreshed")
            except Exception as e:
                logger.error(f"Etcd lease keepalive refresh failed "
                             f"({type(e).__name__}: {e})")

    @staticmethod
    def _extract_event(event) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Pull (key, value, event_type) out of an etcd3 watch event.

        Defensive across library event shapes: flat (.key/.value/.type) and
        nested (.kv.key/.kv.value). bytes are decoded to str. event_type is
        normalized to a name like 'PUT' / 'DELETE' when possible.
        """
        key = getattr(event, "key", None)
        value = getattr(event, "value", None)
        etype = getattr(event, "type", None)
        if key is None and hasattr(event, "kv"):
            kv = event.kv
            key = getattr(kv, "key", None)
            if value is None:
                value = getattr(kv, "value", None)
        if isinstance(key, bytes):
            key = key.decode("utf-8", "replace")
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if etype is not None:
            etype = getattr(etype, "name", None) or str(etype)
        return key, value, etype