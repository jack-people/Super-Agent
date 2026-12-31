"""Verify the installed wheel from a directory outside the source checkout."""
import http.client
import json
import os
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading


def main():
    with TemporaryDirectory(prefix="super-agent-installed-") as directory:
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env.pop("SUPER_AGENT_DATABASE_URL", None)
        process = subprocess.Popen(
            [sys.executable, "-u", "-m", "super_agent", "--web-backend", "fastapi", "--port", "0"],
            cwd=directory, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8",
        )
        def stop_process():
            if process.poll() is not None:
                return
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            else:
                process.terminate()

        deadline = threading.Timer(30, stop_process)
        deadline.start()
        connection = None
        try:
            first = process.stdout.readline()
            match = re.search(r"http://127\.0\.0\.1:(\d+)", first)
            assert match, first
            connection = http.client.HTTPConnection("127.0.0.1", int(match[1]), timeout=5)
            connection.request("GET", "/")
            response = connection.getresponse()
            assert response.status == 200
            assert "Super-Agent" in response.read().decode("utf-8")
            connection.request("GET", "/preview-frame")
            response = connection.getresponse()
            assert response.status == 200
            assert "sandbox allow-scripts;" in response.getheader("Content-Security-Policy", "")
            assert b"function render(" in response.read()
            connection.request("GET", "/api/status")
            response = connection.getresponse()
            status = json.loads(response.read())
            assert status["mode"] == "simulation"
            assert status["database_backend"] == "sqlite"
            print("PASS installed wheel serves Dashboard outside source checkout")
        finally:
            if connection:
                connection.close()
            stop_process()
            process.wait(timeout=10)
            deadline.cancel()
            process.stdout.close()


if __name__ == "__main__":
    main()
