"""Launch the Windows OpenSandbox server with per-connection Docker pipe recovery."""
from __future__ import annotations

from functools import wraps
import logging

_LOG = logging.getLogger("opensandbox_server.docker_pipe")
# INVALID_HANDLE, BROKEN_PIPE, NO_DATA, PIPE_NOT_CONNECTED.
_DISCONNECTED = {6, 109, 232, 233}


def install_guard(connection, peek, pipe_error):
    """Guard only Docker's named-pipe connection class in this server process.

    docker-py pools by URL and skips urllib3's socket check on Windows.
    The connection is exclusively checked out while request() runs. Closing it
    resets HTTP state and the next send opens a fresh pipe automatically.
    """
    request = connection.request
    if getattr(request, "_super_agent_guard", False):
        return

    @wraps(request)
    def guarded(self, method, url, body=None, *args, **kwargs):
        sock = self.sock
        if sock is not None:
            try:
                # Non-consuming check of this actual handle, including POSTs.
                peek(sock._handle, 1)
            except pipe_error as exc:
                if exc.winerror not in _DISCONNECTED:
                    raise
                self.close()
                _LOG.warning("Docker pipe disconnected (%d), reconnecting before send", exc.winerror)
        try:
            return request(self, method, url, body, *args, **kwargs)
        except pipe_error as exc:
            # Docker may have restarted between the probe and WriteFile.
            # Never replay a mutation or a stream, even on a broken pipe.
            if (exc.winerror not in _DISCONNECTED or method not in ("GET", "HEAD")
                    or body not in (None, b"", "")):
                raise
            self.close()
            _LOG.warning("Docker pipe disconnected (%d), retrying read once", exc.winerror)
            return request(self, method, url, body, *args, **kwargs)

    guarded._super_agent_guard = True
    connection.request = guarded


def main():
    import docker
    from docker.transport.npipeconn import NpipeHTTPConnection
    import pywintypes
    import win32pipe
    from opensandbox_server.cli import main as serve

    install_guard(NpipeHTTPConnection, win32pipe.PeekNamedPipe, pywintypes.error)
    # Check the engine using the server's own SDK and environment.
    client = docker.from_env(timeout=5)
    try:
        if not client.ping():
            raise RuntimeError("Docker Engine ping failed")
    finally:
        client.close()
    serve()


if __name__ == "__main__":
    main()
