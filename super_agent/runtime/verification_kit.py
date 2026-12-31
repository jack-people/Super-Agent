"""Optional sa_testkit helpers inside the isolated test process. No host access."""
import json
import subprocess
import time
from pathlib import Path


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def node(source, data=None, *, timeout=30):
    """Evaluate a Node program with JSON stdin and stdout when Node is installed."""
    run = subprocess.run(["node", "-e", source], input=json.dumps(data), text=True,
                         capture_output=True, timeout=timeout)
    if run.returncode:
        raise RuntimeError(run.stderr or f"node exited with {run.returncode}")
    return json.loads(run.stdout)


def request(app, path="/", method="GET", body=b"", headers=None):
    """Call a WSGI application in memory. No outgoing connection or listener."""
    from io import BytesIO
    from urllib.parse import urlsplit, unquote
    from wsgiref.util import setup_testing_defaults

    url = urlsplit(path)
    env = {}
    setup_testing_defaults(env)
    env.update(REQUEST_METHOD=method, PATH_INFO=unquote(url.path, encoding="latin1"),
               QUERY_STRING=url.query, CONTENT_LENGTH=str(len(body)))
    env["wsgi.input"] = BytesIO(body)
    for key, value in (headers or {}).items():
        name = key.upper().replace("-", "_")
        env[name if name in ("CONTENT_TYPE", "CONTENT_LENGTH") else "HTTP_" + name] = value
    result = {}
    stream = BytesIO()

    def start(status, pairs, exc_info=None):
        result.update(status=int(status.split()[0]), headers=pairs)
        return stream.write

    response = app(env, start)
    try:
        for part in response:
            stream.write(part)
    finally:
        if hasattr(response, "close"):
            response.close()
    return result["status"], result["headers"], stream.getvalue()


def measure(fn, *args, **kwargs):
    start = time.perf_counter()
    value = fn(*args, **kwargs)
    return value, (time.perf_counter() - start) * 1000


def observe(label, value):
    """Print a supplemental observation. This never issues a trusted verdict."""
    print(json.dumps({"label": label, "value": value}, ensure_ascii=False, default=str))
    return value


def element(locator):
    """Read an actual Playwright locator. Let strict-mode errors surface."""
    return {"text": locator.inner_text(), "visible": locator.is_visible(), "box": locator.bounding_box()}
