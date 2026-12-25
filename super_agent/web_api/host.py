"""One in-process ASGI listener, with the lifecycle used by the CLI and HTTP tests."""
import asyncio
import socket
import threading

import uvicorn

from ..domain.errors import UserError
from .asgi import create_app


class _Listener(uvicorn.Server):
    def __init__(self, config):
        super().__init__(config)
        self.ready = threading.Event()

    async def startup(self, sockets=None):
        await super().startup(sockets=sockets)
        if self.started:
            self.ready.set()


class WebServer:
    def __init__(self, runtime, host, port, token, webhook_secret, *, factory=create_app):
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.socket.bind((host, port))
            self.server_address = self.socket.getsockname()
            self.server_port = self.server_address[1]
            self.api = factory(runtime, host, self.server_port, token, webhook_secret)
            self._server = _Listener(uvicorn.Config(
                self.api, host=host, port=self.server_port, workers=1, lifespan="on",
                proxy_headers=False, access_log=False, server_header=False, log_config=None,
                http="h11", ws="none", timeout_keep_alive=5))
            self.socket.listen()
        except BaseException:
            self.socket.close()
            raise
        self._done = threading.Event()
        self._thread = None

    def serve_forever(self, poll_interval=0.5):
        self._thread = threading.current_thread()
        try:
            asyncio.run(self._server.serve(sockets=[self.socket]))
        except (Exception, SystemExit):
            # The CLI reports a sanitized failure via start() or handle_request().
            self._server.started = False
        finally:
            self.socket.close()
            self._done.set()
            self._server.ready.set()

    def start(self):
        thread = threading.Thread(target=self.serve_forever, name="super-agent-web")
        thread.start()
        self._server.ready.wait()
        if not self._server.started or self._done.is_set():
            raise UserError("FastAPI listener failed to start")

    def handle_request(self):
        # Uvicorn serves concurrently. Keep signal and child supervision in the main thread.
        if self._done.wait(0.2):
            raise UserError("FastAPI listener stopped unexpectedly")

    def check_running(self):
        if self._done.is_set():
            raise UserError("API listener stopped unexpectedly")

    def shutdown(self):
        self.api.state.closing.set()
        self._server.should_exit = True
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join()

    def server_close(self):
        self.shutdown()
        self.socket.close()
