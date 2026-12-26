"""Lossy, payload-free wake hints. Only committed database rows authorize work."""
import threading
import time

from ..roles import COORDINATION
from .postgres_ha import inspect_primary
from .traffic import count_event


class QueueWake:
    def __init__(self, store, dsn, config, event=None):
        self.store = store
        self._dsn = dsn
        self._config = config
        self._event = event
        self._stop = threading.Event()
        self._pending = threading.Event()
        self._threads = []
        role = config.runtime_role
        if role == "api" or role in COORDINATION:
            self._channel = "sa_inbox" if role == "api" else "sa_tasks"
            self._add("publish", self._send)
        if role == "worker" or role in COORDINATION:
            self._add("listen", self._receive)

    def _add(self, name, handler):
        self._threads.append(threading.Thread(target=self._run, args=(name, handler),
                                              name="sa-queue-" + name, daemon=True))

    def start(self):
        for thread in self._threads:
            thread.start()

    def close(self):
        self._stop.set()
        self._pending.set()
        deadline = time.monotonic() + 2.5
        for thread in self._threads:
            if thread.ident is not None:
                thread.join(max(0, deadline - time.monotonic()))

    def publish(self):
        # Collapse bursts and never wait on PostgreSQL in the caller.
        self._pending.set()

    def _run(self, name, handler):
        import psycopg

        delay = 0.25
        while not self._stop.is_set():
            try:
                with psycopg.connect(self._dsn, autocommit=True, target_session_attrs="read-write",
                                     connect_timeout=2, application_name="sa-queue-" + name) as conn:
                    conn.execute("SET statement_timeout='2s'")
                    inspect_primary(conn, self._config, require_sync=False)
                    for _ in handler(conn):
                        delay = 0.25
                        if self._stop.is_set():
                            return
            except Exception:
                count_event(self.store, "queue_wake_failures")
                self._stop.wait(delay)
                delay = min(5, 2 * delay)

    def _send(self, conn):
        while not self._stop.is_set():
            self._pending.wait()
            if self._stop.is_set():
                return
            self._pending.clear()
            conn.execute("SELECT pg_notify(%s, '')", (self._channel,))
            count_event(self.store, "queue_wake_sent")
            yield

    def _receive(self, conn):
        conn.execute("LISTEN sa_tasks" if self._config.runtime_role == "worker" else "LISTEN sa_inbox")
        self._event.set()  # Rescan after every successful subscription, including reconnect.
        while not self._stop.is_set():
            for notice in conn.notifies(timeout=0.4):
                if self._stop.is_set():
                    return
                if not notice.payload:
                    self._event.set()
                    count_event(self.store, "queue_wake_received")
            yield
