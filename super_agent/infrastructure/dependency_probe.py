"""Real dependency health probes: PostgreSQL, Docker, OpenSandbox and the model service.

The Watchdog calls :meth:`DependencyProbe.__call__` before re-queuing a task that
failed with a transient error, and that call happens inside a write transaction.
Probes therefore run in parallel under a single timeout *and* a total budget, and
results are cached briefly. Status text never contains DSNs, keys, query strings
or response bodies.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as _FutureTimeout
from dataclasses import asdict, dataclass
import math
import os
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

POSTGRESQL = "postgresql"
DOCKER = "docker"
OPENSANDBOX = "opensandbox"
MODEL_SERVICE = "model_service"

_TRANSIENT_CATEGORIES = ("connection", "timeout")


@dataclass(frozen=True)
class DependencyStatus:
    name: str
    required: bool
    healthy: bool
    detail: str
    latency_ms: float

    def to_dict(self) -> dict:
        return asdict(self)


def _safe_target(url: str) -> str:
    """Reduce a URL to scheme://host:port so credentials and paths never leak."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "invalid-url"
    host = parts.hostname or ""
    if not host:
        return "invalid-url"
    target = f"{parts.scheme}://{host}"
    if parts.port:
        target += f":{parts.port}"
    return target


def _is_loopback(url: str) -> bool:
    try:
        return urllib.parse.urlsplit(url).hostname in ("127.0.0.1", "localhost", "::1")
    except ValueError:
        return False


def _http_get(url: str, headers: dict[str, str], timeout: float) -> int:
    """Perform GET and return the HTTP status code. Raises on transport failure."""
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        try:
            exc.read(1)
        except Exception:
            pass
        finally:
            exc.close()
        return int(exc.code)


def _tcp_reachable(url: str, timeout: float) -> bool:
    parts = urllib.parse.urlsplit(url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    try:
        with socket.create_connection((parts.hostname, port), timeout=timeout):
            return True
    except OSError:
        return False


def _transport_detail(exc: BaseException) -> str:
    if isinstance(exc, _FutureTimeout) or isinstance(exc, TimeoutError):
        return "timed out"
    if isinstance(exc, urllib.error.URLError):
        return f"unreachable ({type(exc.reason).__name__})"
    if isinstance(exc, subprocess.TimeoutExpired):
        return "timed out"
    return f"error ({type(exc).__name__})"


class DependencyProbe:
    """Probe only the services the current deployment actually depends on."""

    def __init__(
        self,
        config,
        *,
        database_url: str | None = None,
        env=None,
        http_get=None,
        docker_runner=None,
        postgres_connect=None,
        postgres_check=None,
    ):
        self.config = config
        self.database_url = database_url
        self._env = os.environ if env is None else env
        self._http_get = http_get or _http_get
        self._docker_runner = docker_runner or self._run_docker
        self._postgres_connect = postgres_connect or self._connect_postgres
        self._postgres_check = postgres_check
        self._cache: tuple[float, tuple[DependencyStatus, ...]] | None = None

    # -- individual checks -------------------------------------------------
    def _timeout(self) -> float:
        return float(getattr(self.config, "dependency_probe_timeout_seconds", 2.5))

    def _check_postgres(self, timeout: float) -> DependencyStatus:
        url = self.database_url or ""
        if not url.startswith(("postgresql://", "postgres://")):
            return DependencyStatus(POSTGRESQL, False, True, "sqlite (local file)", 0.0)
        started = time.monotonic()
        try:
            if self._postgres_check is not None:
                self._postgres_check(timeout)
            else:
                with self._postgres_connect(url, timeout) as connection:
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT 1")
                        cursor.fetchone()
            return DependencyStatus(POSTGRESQL, True, True, "SELECT 1 ok", self._ms(started))
        except Exception as exc:
            return DependencyStatus(POSTGRESQL, True, False, _transport_detail(exc), self._ms(started))

    def _check_docker(self, timeout: float) -> DependencyStatus:
        domain = getattr(self.config, "opensandbox_domain", "") or ""
        needed = getattr(self.config, "executor_mode", "") in ("opensandbox", "direct_model") and _is_loopback(domain)
        if not needed:
            return DependencyStatus(DOCKER, False, True, "not required", 0.0)
        started = time.monotonic()
        try:
            version = self._docker_runner(timeout)
            if version:
                return DependencyStatus(DOCKER, True, True, f"server {version}"[:80], self._ms(started))
            return DependencyStatus(DOCKER, True, False, "docker unavailable", self._ms(started))
        except Exception as exc:
            return DependencyStatus(DOCKER, True, False, _transport_detail(exc), self._ms(started))

    def _check_opensandbox(self, timeout: float) -> DependencyStatus:
        if getattr(self.config, "executor_mode", "") not in ("opensandbox", "direct_model"):
            return DependencyStatus(OPENSANDBOX, False, True, "not required", 0.0)
        domain = (getattr(self.config, "opensandbox_domain", "") or "").rstrip("/")
        key_name = getattr(self.config, "opensandbox_api_key_env", "OPEN_SANDBOX_API_KEY")
        headers = {}
        key = (self._env.get(key_name) or "").strip()
        if key:
            headers["OPEN-SANDBOX-API-KEY"] = key
        started = time.monotonic()
        try:
            code = self._http_get(f"{domain}/sandboxes", headers, timeout)
        except Exception as exc:
            return DependencyStatus(OPENSANDBOX, True, False, _transport_detail(exc), self._ms(started))
        return self._http_status(OPENSANDBOX, True, code, _safe_target(domain), self._ms(started))

    def _check_model(self, timeout: float) -> DependencyStatus:
        if getattr(self.config, "evaluator_mode", "rules") != "model_gateway":
            return DependencyStatus(MODEL_SERVICE, False, True, "not required", 0.0)
        endpoint = (getattr(self.config, "evaluator_endpoint", "") or "").strip()
        if not endpoint:
            return DependencyStatus(MODEL_SERVICE, False, True, "not configured", 0.0)
        target = _safe_target(endpoint)
        started = time.monotonic()
        provider = getattr(self.config, "evaluator_provider", "openai_compatible")
        if provider != "openai_compatible":
            # Other vendors need vendor-specific authenticated requests; check reachability only.
            try:
                reachable = _tcp_reachable(endpoint, timeout)
            except Exception as exc:
                return DependencyStatus(MODEL_SERVICE, True, False, _transport_detail(exc), self._ms(started))
            detail = "reachable (unauthenticated)" if reachable else "unreachable"
            return DependencyStatus(MODEL_SERVICE, True, reachable, detail, self._ms(started))
        base = endpoint.rstrip("/")
        if urllib.parse.urlsplit(base).path.rstrip("/") in ("", "/v1"):
            url = f"{base}/models"
        else:
            url = base
        headers = {}
        key = (self._env.get(getattr(self.config, "evaluator_api_key_env", "SUPER_AGENT_LLM_API_KEY")) or "").strip()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            code = self._http_get(url, headers, timeout)
        except Exception as exc:
            return DependencyStatus(MODEL_SERVICE, True, False, _transport_detail(exc), self._ms(started))
        return self._http_status(MODEL_SERVICE, True, code, target, self._ms(started))

    # -- helpers -----------------------------------------------------------
    @staticmethod
    def _http_status(name, required, code, target, latency) -> DependencyStatus:
        if 200 <= code < 300:
            return DependencyStatus(name, required, True, f"http {code} ({target})", latency)
        if code in (401, 403):
            return DependencyStatus(name, required, False, f"authentication rejected ({target})", latency)
        return DependencyStatus(name, required, False, f"http {code} ({target})", latency)

    @staticmethod
    def _ms(started: float) -> float:
        return round((time.monotonic() - started) * 1000.0, 1)

    @staticmethod
    def _run_docker(timeout: float) -> str:
        docker = shutil.which("docker")
        if not docker:
            return ""
        # Ask the daemon for its version without collecting the full system
        # inventory. A working client alone does not establish daemon health.
        result = subprocess.run(
            [docker, "version", "--format", "{{.Server.Version}}"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, shell=False,
        )
        version = result.stdout.strip()
        return version[:40] if result.returncode == 0 and version not in ("<nil>", "<no value>") else ""

    @staticmethod
    def _connect_postgres(dsn: str, timeout: float):
        import psycopg
        from psycopg.rows import dict_row

        return psycopg.connect(dsn, row_factory=dict_row, target_session_attrs="read-write",
                               connect_timeout=max(1, math.ceil(timeout)))

    # -- public API --------------------------------------------------------
    def statuses(self, *, force: bool = False) -> tuple[DependencyStatus, ...]:
        cache_seconds = float(getattr(self.config, "dependency_probe_cache_seconds", 5.0))
        now = time.monotonic()
        if not force and self._cache is not None and now - self._cache[0] < cache_seconds:
            return self._cache[1]
        timeout = self._timeout()
        checks = (self._check_postgres, self._check_docker, self._check_opensandbox, self._check_model)
        budget = timeout * 1.5 + 0.5
        results: dict[str, DependencyStatus | None] = {}
        pool = None
        try:
            pool = ThreadPoolExecutor(max_workers=len(checks), thread_name_prefix="dep-probe")
            futures = {pool.submit(check, timeout): check for check in checks}
            for future, check in futures.items():
                remaining = max(0.1, budget - (time.monotonic() - now))
                try:
                    results[check.__name__] = future.result(timeout=remaining)
                except Exception:
                    results[check.__name__] = None
        except RuntimeError:
            pass  # cannot start threads; every missing entry is reported unhealthy below
        finally:
            if pool is not None:
                # Never wait for a hung probe: the caller may hold a write transaction.
                pool.shutdown(wait=False, cancel_futures=True)
        order = (POSTGRESQL, DOCKER, OPENSANDBOX, MODEL_SERVICE)
        resolved = []
        for name, check in zip(order, checks):
            status = results.get(check.__name__)
            if status is None:
                status = DependencyStatus(name, True, False, "probe did not complete", round(budget * 1000.0, 1))
            resolved.append(status)
        self._cache = (now, tuple(resolved))
        return self._cache[1]

    def unhealthy(self) -> tuple[DependencyStatus, ...]:
        return tuple(s for s in self.statuses() if s.required and not s.healthy)

    def snapshot(self) -> dict:
        statuses = self.statuses(force=True)
        return {
            "healthy": all(s.healthy for s in statuses if s.required),
            "dependencies": [s.to_dict() for s in statuses],
        }

    def __call__(self, category: str | None = None) -> bool:
        """Watchdog hook: True only when every required dependency is healthy."""
        try:
            if category is not None and category not in _TRANSIENT_CATEGORIES:
                return True
            return not self.unhealthy()
        except Exception:
            return False


__all__ = [
    "DOCKER", "MODEL_SERVICE", "OPENSANDBOX", "POSTGRESQL",
    "DependencyProbe", "DependencyStatus", "_safe_target",
]
