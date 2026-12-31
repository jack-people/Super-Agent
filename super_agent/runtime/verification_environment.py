"""Shared offline environments. Only unused, empty sandboxes may enter the warm pool."""
from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
from threading import Lock, Timer
from time import monotonic

_LOG = logging.getLogger(__name__)
_RENEWABLE_SECONDS = 300


TOOLS = (" Optional Python module sa_testkit: observe(label,value) logs and returns value, "
         "element(locator) reads text/visible/box, measure(fn,*args) returns (value,ms), read_json(path), "
         "request(wsgi_app,path,method,body_bytes,headers) returns (status,headers,bytes), "
         "node(js,data) uses JSON stdin/stdout if Node is installed.")


def toolkit():
    # Supply the same module without writing to the project or changing its import path.
    source = Path(__file__).with_name("verification_kit.py").read_text(encoding="utf-8")
    return ("import sys, types\n_sa_kit = types.ModuleType('sa_testkit')\n"
            f"exec({source!r}, _sa_kit.__dict__)\nsys.modules['sa_testkit'] = _sa_kit\n")


def _blank(client, image, timeout):
    return client.create_sandbox(image=image, timeout_seconds=timeout, network_policy="deny_all", env={})


class VerificationEnvironments:
    """One speculative spare per SDK connection, shared by all its tasks.

    A checkout is destructive. There is deliberately no check-in API. Even the
    first file upload happens *after* ownership has passed to a single caller.
    Builders, browser trials and arbitrary test code never inherit a workspace.
    """

    def __init__(self, client):
        self._client = client
        self._lock = Lock()
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="verification-spare")
        self._spare = None
        self._renewals = {}
        self._closed = False

    def _schedule(self, sid):
        """An unlimited task can hold a spare indefinitely while its owner is alive."""
        timer = Timer(_RENEWABLE_SECONDS / 3, self._renew, (sid,))
        timer.daemon = True
        self._renewals[sid] = timer
        timer.start()

    def _renew(self, sid):
        with self._lock:
            if sid not in self._renewals or self._closed:
                return
        try:
            self._client.renew_sandbox(sid, _RENEWABLE_SECONDS)
        except Exception:
            _LOG.warning("Unable to renew active verification lease")
        with self._lock:
            if sid in self._renewals and not self._closed:
                self._schedule(sid)

    def release(self, sid):
        with self._lock:
            timer = self._renewals.pop(sid, None)
        if timer is not None:
            timer.cancel()

    def _discard(self, future):
        if future.cancel():
            return
        try:
            sid = future.result()
        except Exception:
            return  # No identifier. The server lease is always finite.
        try:
            self._client.delete_sandbox(sid)
        except Exception:
            _LOG.warning("Idle test sandbox cleanup failed. Waiting for server expiry.", exc_info=False)

    def _expire(self, future):
        with self._lock:
            if self._spare is not None and self._spare[1] is future:
                self._spare = None
                # Drain cleanup on the same worker before the SDK loop stops.
                self._worker.submit(self._discard, future)

    def _prime(self, key):
        image, timeout = key
        # Never preallocate an unlimited lease or consume the command's time budget.
        if timeout is None:
            timeout = _RENEWABLE_SECONDS
        if timeout <= 120:
            return
        with self._lock:
            if self._closed or self._spare is not None:
                return
            ttl = min(60, timeout - 120)
            future = self._worker.submit(_blank, self._client, image, timeout)
            timer = Timer(ttl, self._expire, (future,))
            timer.daemon = True
            self._spare = (key, future, monotonic() + ttl, timer)
            timer.start()

    def acquire(self, image, timeout):
        key = (image, timeout)
        future = None
        with self._lock:
            if self._closed:
                raise RuntimeError("verification environment service closed")
            if self._spare is not None and self._spare[0] == key:
                _, future, expires, timer = self._spare
                self._spare = None
                timer.cancel()
        sid = None
        if future is not None:
            try:
                sid = future.result()
            except Exception:
                _LOG.info("Empty test environment unavailable, creating on demand")
            if sid is not None and monotonic() >= expires:
                self._discard(future)
                sid = None
        if sid is None:
            sid = _blank(self._client, image, timeout if timeout is not None else _RENEWABLE_SECONDS)
        if timeout is None:
            try:
                with self._lock:
                    if self._closed:
                        raise RuntimeError("verification environment service closed")
                    self._schedule(sid)
            except Exception:
                self._client.delete_sandbox(sid)
                raise
        try:
            self._prime(key)
        except Exception:
            # Speculation must not lose the checked-out environment.
            _LOG.warning("Unable to prewarm the next test environment")
        return sid

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for timer in self._renewals.values():
                timer.cancel()
            self._renewals.clear()
            spare, self._spare = self._spare, None
        if spare is not None:
            spare[3].cancel()
            self._discard(spare[1])
        self._worker.shutdown(wait=True)


def acquire(config, client, *, timeout=None):
    """Always use the configured image and offline policy, including on custom transports."""
    if timeout is None:
        timeout = config.opensandbox_timeout_seconds
    return checkout(client, config.opensandbox_image, timeout, prewarm=getattr(config, "verifier_prewarm", True))


def checkout(client, image, timeout, *, prewarm=True):
    pool = getattr(client, "verification_environments", None)
    if isinstance(pool, VerificationEnvironments) and prewarm and (timeout is None or timeout > 120):
        return pool.acquire(image, timeout)
    return _blank(client, image, timeout)
