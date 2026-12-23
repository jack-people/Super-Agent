"""Offline recovery contracts and an opt-in Windows Docker transport check."""
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts.opensandbox_server_guard import install_guard


class PipeError(Exception):
    def __init__(self, code):
        self.winerror = code


class PipeRecoveryTests(unittest.TestCase):
    def setUp(self):
        class Connection:
            def __init__(self):
                self.sock = SimpleNamespace(_handle=123)
                self.send = Mock(return_value="ok")

            def request(self, method, url, body=None, **kwargs):
                return self.send(method, url, body, **kwargs)

            def close(self):
                self.sock = None

        self.peek = Mock()
        install_guard(Connection, self.peek, PipeError)
        install_guard(Connection, self.peek, PipeError)
        self.conn = Connection()

    def test_healthy_handle_reused_without_touching_fresh_connection(self):
        self.conn.request("GET", "/_ping")
        self.conn.close()
        self.conn.request("GET", "/_ping")
        self.peek.assert_called_once_with(123, 1)

    def test_disconnect_before_post_reconnects_before_single_send(self):
        self.peek.side_effect = PipeError(109)
        self.conn.request("POST", "/containers/create", body=b"{}", headers={})
        self.assertIsNone(self.conn.sock)
        self.conn.send.assert_called_once_with("POST", "/containers/create", b"{}", headers={})

    def test_disconnect_during_read_retries_once(self):
        self.conn.send.side_effect = [PipeError(232), "image"]
        self.assertEqual(self.conn.request("GET", "/images/example/json"), "image")
        self.assertEqual(self.conn.send.call_count, 2)
        self.assertIsNone(self.conn.sock)

    def test_persistent_disconnect_is_bounded(self):
        self.conn.send.side_effect = PipeError(233)
        with self.assertRaises(PipeError):
            self.conn.request("GET", "/_ping")
        self.assertEqual(self.conn.send.call_count, 2)

    def test_no_mutation_stream_or_access_error_replay(self):
        for method, body, code in [("POST", None, 232), ("DELETE", None, 109),
                                   ("GET", b"body", 232), ("GET", None, 5)]:
            self.conn.send.reset_mock()
            self.conn.send.side_effect = PipeError(code)
            with self.assertRaises(PipeError):
                self.conn.request(method, "/", body)
            self.conn.send.assert_called_once()
        self.peek.side_effect = PipeError(5)
        self.conn.send.reset_mock()
        with self.assertRaises(PipeError):
            self.conn.request("GET", "/")
        self.conn.send.assert_not_called()

    def test_sdk_never_replays_unknown_creation(self):
        from opensandbox.exceptions.sandbox import SandboxApiException
        from super_agent.runtime.opensandbox_executor import OpenSandboxSdkClient

        client = OpenSandboxSdkClient.__new__(OpenSandboxSdkClient)
        client._Sandbox = Mock()
        client._network_policy = Mock()
        client._conn = None
        client.timeout = 5
        for status in (500, 403):
            exc = SandboxApiException("private detail", status_code=status)
            client._call = Mock(side_effect=exc)
            client._Sandbox.reset_mock()
            with self.assertRaises(RuntimeError if status == 500 else SandboxApiException) as caught:
                client.create_sandbox(image="example", timeout_seconds=60, env={}, network_policy="deny_all")
            client._Sandbox.create.assert_called_once()
            client._call.assert_called_once()
            if status == 500:
                self.assertIn("未重发", str(caught.exception))
                self.assertNotIn("private detail", str(caught.exception))
            else:
                self.assertIs(caught.exception, exc)


@unittest.skipUnless(os.name == "nt" and os.getenv("SUPER_AGENT_TEST_DOCKER_PIPE") == "1",
                     "requires the Windows OpenSandbox runtime and Docker Desktop")
class LivePipeTests(unittest.TestCase):
    def test_real_broken_handle_and_write_failure(self):
        import docker
        from docker.transport.npipeconn import NpipeHTTPConnection
        import pywintypes
        import win32pipe

        # Only damage this disposable client's connection. No daemon restart.
        with patch.object(NpipeHTTPConnection, "request", NpipeHTTPConnection.request):
            install_guard(NpipeHTTPConnection, win32pipe.PeekNamedPipe, pywintypes.error)
            client = docker.from_env(timeout=5)
            self.addCleanup(client.close)
            self.assertTrue(client.ping())
            api = client.api
            url = api._url("/_ping")
            pool = api.get_adapter(url).get_connection(url)
            conn = pool._get_conn(timeout=1)
            self.assertIsInstance(conn, NpipeHTTPConnection)
            reader, writer = win32pipe.CreatePipe(None, 0)
            writer.Close()
            conn.sock._handle.Close()
            conn.sock._handle = reader
            pool._put_conn(conn)
            with self.assertLogs("opensandbox_server.docker_pipe", level="WARNING") as logs:
                self.assertTrue(client.ping())
            self.assertIn("before send", logs.output[0])
            conn = pool._get_conn(timeout=1)
            with patch.object(conn.sock, "sendall", side_effect=pywintypes.error(232, "WriteFile", "test")):
                pool._put_conn(conn)
                with self.assertLogs("opensandbox_server.docker_pipe", level="WARNING") as logs:
                    self.assertTrue(client.ping())
            self.assertIn("retrying read once", logs.output[0])
