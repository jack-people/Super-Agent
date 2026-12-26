"""Opt-in isolated ingress drill. See docs/api-ingress.md. No published ports or host DB."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parent.parent
APP = "super-agent-ingress-check:5c"
PROXY = "haproxy:3.2-alpine"
HOST = "entry"
DSN = "postgresql://postgres@db/ingress_test"
SETTINGS = dict(repository="demo/ingress", workers=1, api_offline_max_pending=1,
                allowed_actors=["alice", "v1:demo"], managed_workspace_root="/tmp/projects")


def certificates(root):
    """Independent, single-use issuers for the three trust directions."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID as Usage, NameOID

    def issue(name, issuer=None, usage=None):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.now(timezone.utc)
        builder = (x509.CertificateBuilder().subject_name(subject)
                   .issuer_name(issuer[0].subject if issuer else subject)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
                   .add_extension(x509.BasicConstraints(ca=issuer is None, path_length=None), critical=True))
        if usage:
            builder = (builder.add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
                       .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False))
        return builder.sign(issuer[1] if issuer else key, hashes.SHA256()), key

    def save(folder, file, pair, private=False):
        path = root / folder / file
        path.parent.mkdir(exist_ok=True)
        data = pair[0].public_bytes(serialization.Encoding.PEM)
        if private:
            data += pair[1].private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption())
        path.write_bytes(data)
        path.chmod(0o644)  # Temporary parent directory is private to the drill.

    service, nodes, clients = (issue(name) for name in ("entry-ca", "node-ca", "client-ca"))
    save("client", "service-ca.pem", service)
    save("client", "node-ca.pem", nodes)
    save("client", "wrong.pem", issue("wrong", clients, Usage.CLIENT_AUTH), True)
    for side in "ab":
        api, gateway = "api-" + side, "gateway-" + side
        save(api, "node.pem", issue(api, nodes, Usage.SERVER_AUTH), True)
        save(api, "gateway-ca.pem", clients)
        save(gateway, "service.pem", issue(HOST, service, Usage.SERVER_AUTH), True)
        save(gateway, "gateway.pem", issue(gateway, clients, Usage.CLIENT_AUTH), True)
        save(gateway, "node-ca.pem", nodes)


def build_lab(root, project):
    certificates(root)
    config = root / "api.json"
    config.write_text(json.dumps(SETTINGS), encoding="utf-8")
    empty = root / "empty"
    empty.mkdir()
    password = secrets.token_urlsafe(32)
    env = dict(os.environ, NODE_IP="127.0.0.1", API_IMAGE=APP, SUPER_AGENT_DATABASE_URL=DSN,
               SUPER_AGENT_API_CONFIG=str(config), API_DB_DIR=str(empty), SERVICE_HOST=HOST,
               API_A="relay-a", API_B="relay-b", GATEWAY_IP="127.0.0.1")
    env.pop("COMPOSE_FILE", None)
    services = {}

    def template(name, **settings):
        out = subprocess.check_output(["docker", "compose", "-p", project,
                                       "-f", f"compose.{name}.yaml", "config", "--format", "json"],
                                      env=dict(env, **settings), cwd=ROOT, timeout=30)
        result = json.loads(out)["services"]
        for spec in result.values():
            for key in ("ports", "restart", "networks"):
                spec.pop(key, None)
        return result

    for side in "ab":
        relay, api, gateway = ("relay-" + side, "api-" + side, "gateway-" + side)
        node = template("api-node", NODE_TLS_DIR=str(root / api))
        services[relay] = node["relay"]
        runtime = services[api] = node["api"]
        runtime["environment"]["PGPASSWORD"] = password
        runtime.update(network_mode="service:" + relay, depends_on=[relay, "db"])
        for mount in runtime["volumes"]:
            if mount["type"] == "volume":
                mount["source"] = "state-" + side
        services[gateway] = template("gateway", GATEWAY_TLS_DIR=str(root / gateway))["gateway"]
    crossed = services["crossed"] = template("gateway", GATEWAY_TLS_DIR=str(root / "gateway-a"))["gateway"]
    crossed["environment"].update(API_A="relay-b", API_B="relay-a")
    services["db"] = dict(image="postgres:19", environment=dict(POSTGRES_DB="ingress_test",
                          POSTGRES_PASSWORD=password), healthcheck=dict(test=["CMD", "pg_isready", "-U", "postgres",
                          "-d", "ingress_test", "-h", "127.0.0.1"], interval="1s", timeout="3s", retries=40))
    services[HOST] = dict(image=PROXY, environment=dict(SERVICE_HOST=HOST, GATEWAY_A="gateway-a",
                          GATEWAY_B="gateway-b"), volumes=[
                              f"{ROOT / 'docker/tcp-entry.cfg'}:/usr/local/etc/haproxy/haproxy.cfg:ro",
                              f"{root / 'client/service-ca.pem'}:/tls/service-ca.pem:ro"])
    services["client"] = dict(image=APP, environment=dict(PGPASSWORD=password, INGRESS_TEST_CLIENT="1"),
                              volumes=[f"{Path(__file__).resolve()}:/drill.py:ro", f"{root / 'client'}:/tls:ro"],
                              entrypoint=["sleep", "infinity"], healthcheck={"disable": True})
    lab = dict(services=services, networks={"default": {"internal": True}},
               volumes={"state-a": {}, "state-b": {}})
    path = root / "lab.json"
    path.write_text(json.dumps(lab), encoding="utf-8")
    return ["docker", "compose", "-p", project, "-f", str(path)]


def run_lab():
    with tempfile.TemporaryDirectory(prefix="sa-ingress-") as directory:
        cmd = build_lab(Path(directory), "sa-ingress-" + secrets.token_hex(6))

        def compose(*args):
            return subprocess.check_output([*cmd, *args], cwd=ROOT, timeout=100, text=True,
                                           encoding="utf-8", errors="replace")

        def start(*names, wait=False):
            compose("up", "-d", "--pull", "never", *(["--wait"] if wait else []), *names)

        def drain(side, enabled):
            operation = "touch()" if enabled else "unlink()"
            compose("exec", "-T", "api-" + side, "python", "-c",
                    f"from pathlib import Path; Path('/var/lib/super-agent/api.drain').{operation}")

        def command(action):
            if action == "stop-api":
                compose("kill", "-s", "SIGKILL", "api-a")
            elif action == "stop-gateway":
                compose("kill", "-s", "SIGKILL", "gateway-a")
            elif action == "recover":
                compose("start", "api-a", "gateway-a")
            elif action in ("drain", "admit"):
                drain("b", action == "drain")
            else:
                raise AssertionError("unknown drill step")

        try:
            start("db", "client", wait=True)
            compose("exec", "-T", "client", "python", "/drill.py", "seed")
            start("api-a", "api-b", wait=True)
            start("gateway-a", "gateway-b", "crossed")
            start(HOST)
            for side in "ab":
                def both_up():
                    logs = compose("logs", "--no-color", "gateway-" + side)
                    return all(f"Server submissions/api-{name} is UP" in logs for name in "ab")
                wait(both_up)
            with subprocess.Popen([*cmd, "exec", "-T", "client", "python", "-u", "/drill.py", "verify"],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
                for line in process.stdout:
                    if line.startswith("@"):
                        command(line.strip()[1:])
                        process.stdin.write("\n")
                        process.stdin.flush()
                    else:
                        print(line.strip())
                if process.wait(timeout=20):
                    raise AssertionError("client failed")
            logs = compose("logs", "--no-color", "gateway-a", "gateway-b")
            for node in ("api-a", "api-b"):
                if "submissions/" + node + " status=202" not in logs:
                    raise AssertionError("missing balanced submission on " + node)
            print("Both submission targets confirmed in gateway logs.")
        except BaseException:
            print(compose("ps", "-a", "--format", "{{.Service}} {{.State}}"))
            print(compose("logs", "--tail", "15", "gateway-a", "gateway-b", "relay-a", "crossed", HOST))
            raise
        finally:
            compose("down", "-v", "--timeout", "3")


def application():
    from super_agent.bootstrap.application import Application
    from super_agent.config import Config
    return Application(Path("/tmp/app"), Config(**SETTINGS, runtime_role="coordinator"), DSN)


def seed():
    from super_agent.config import Config
    from super_agent.infrastructure import service_accounts
    from super_agent.infrastructure.postgres_store import PostgresStore

    PostgresStore(DSN, config=Config(**SETTINGS)).close()
    token = secrets.token_urlsafe(32)
    with closing(application()) as app:
        project = app.projects.create_managed_project(repository=SETTINGS["repository"], owner="alice",
                                                       source="manual", display_name="lab")["id"]
        service_accounts.configure(app.store, "demo", token, [project], service_accounts.SCOPES,
                                   (datetime.now(timezone.utc) + timedelta(days=1)).isoformat())
    Path("/tmp/client.json").write_text(json.dumps([token, project]))


def step(name):
    print("@" + name, flush=True)
    input()


def wait(check, limit=20):
    deadline = time.monotonic() + limit
    while True:
        try:
            result = check()
            if result:
                return result
        except (HTTPException, OSError):
            pass
        if time.monotonic() >= deadline:
            raise AssertionError("condition did not converge")
        time.sleep(0.2)


def api_client(token, project):
    context = ssl.create_default_context(cafile="/tls/service-ca.pem")
    credentials = {"Authorization": "Bearer " + token}

    def request(url, *, key=None, headers=None, auth=True, expected=200, instruction="Add reporting tests",
                gateway=None):
        fields = dict(credentials) if auth else {}
        fields.update(headers or {})
        body = None
        if key:
            fields.update({"Content-Type": "application/json", "Idempotency-Key": key})
            body = json.dumps({"instruction": instruction, "project_id": project})
        with closing(HTTPSConnection(HOST, 8443, context=context, timeout=3)) as conn:
            if gateway:
                sock = socket.create_connection((gateway, 8443), timeout=3)
                conn.sock = context.wrap_socket(sock, server_hostname=HOST)
            conn.request("POST" if body else "GET", url, body, fields)
            with conn.getresponse() as resp:
                raw = resp.read()
                if expected is None:
                    return resp.status
                assert resp.status == expected, (url, resp.status, expected)
                if expected == 503:
                    assert resp.getheader("Retry-After")
                return json.loads(raw) if expected in (200, 202) and raw else None

    def health(kind, expected):
        wait(lambda: request("/health/" + kind, auth=False, expected=None) == expected)

    def stream(task, cursor=None):
        conn = HTTPSConnection(HOST, 8443, context=context, timeout=5)
        fields = dict(credentials)
        if cursor is not None:
            fields["Last-Event-ID"] = str(cursor)
        conn.request("GET", task + "/stream", headers=fields)
        response = conn.getresponse()
        assert response.status == 200, response.status
        name = response.readline().strip()
        data = json.loads(response.readline()[6:])
        assert response.readline().strip() == f"id: {data['cursor']}".encode()
        return conn, response, name, data

    return request, health, stream


def verify():
    request, health, stream = api_client(*json.loads(Path("/tmp/client.json").read_text()))
    path = "/api/v1/tasks"
    health("ready", 200)
    # Same CA, wrong DNS names. Both active checks must reject the crossed node pair.
    request("/health/read", gateway="crossed", expected=503, auth=False)
    request("/health/ready", gateway="crossed", expected=503, auth=False)
    for wrong in (False, True):
        tls = ssl.create_default_context(cafile="/tls/node-ca.pem")
        if wrong:
            tls.load_cert_chain("/tls/wrong.pem")
        try:
            # Verify node identity even in the negative client certificate tests.
            with socket.create_connection(("relay-a", 9443), timeout=3) as sock:
                with tls.wrap_socket(sock, server_hostname="api-a") as channel:
                    channel.sendall(b"GET /health/read HTTP/1.1\r\nHost: node\r\n\r\n")
                    reply = channel.recv(256)
                    assert wrong and b" 403 " in reply
        except ssl.SSLError:
            if wrong:
                raise
    request("/api/status", expected=403)
    request("/health/live", expected=403)
    request("/api/v1/openapi.json", auth=False, expected=401)
    for field in ("Origin", "Forwarded", "X-Forwarded-For", "Host"):
        request("/api/v1/openapi.json", headers={field: "invalid.test"}, expected=403)
    print("TLS, private probe, dashboard and spoofed header checks passed.")
    first = request(path, key="once", expected=202)
    loc = first["location"]
    assert request(path, key="once", expected=202) == first
    health("ready", 503)
    health("read", 200)
    request(path, key="full", expected=503)
    assert request(path, key="once", expected=202) == first
    request(path, key="once", instruction="Changed", expected=409)
    assert request(loc)["status"] == "queued"
    print("Queue full: receipt and replay available, new work rejected.")
    with closing(application()) as app:
        app.start()
        identity = wait(lambda: request(loc).get("task_id"))
    task = path + "/" + identity
    assert request(task)["status"] == "queued"
    step("drain")
    time.sleep(6)
    conn, response, name, snapshot = stream(task)
    assert name == b"event: snapshot" and snapshot["status"] == "queued"
    step("admit")
    time.sleep(6)
    for fault in ("stop-api", "stop-gateway"):
        before = time.monotonic()
        step(fault)
        try:
            while response.readline():
                pass
        except TimeoutError:
            raise AssertionError("stream did not disconnect") from None
        except (HTTPException, OSError):
            pass
        finally:
            response.close()
            conn.close()
        consecutive = 0
        recovered = None
        while consecutive < 10:
            assert time.monotonic() - before < 15, "recovery exceeded target"
            try:
                status = request(loc, expected=None)
            except (HTTPException, OSError):
                status = 0
            if status == 200:
                if consecutive == 0:
                    recovered = time.monotonic() - before
                consecutive += 1
            else:
                consecutive = 0
            time.sleep(0.25)
        assert request(loc)["task_id"] == identity
        assert request(path, key="once")["location"] == loc
        print(f"{fault}: first of ten successful reads at {recovered:.2f}s; original receipt intact.")
        if fault == "stop-api":
            conn, response, name, again = stream(task)
            assert name == b"event: snapshot" and again["cursor"] == snapshot["cursor"]
    with closing(application()) as app:
        assert app.engine.claim()["id"] == identity
        with app.store.tx(write=False) as db:
            for table in ("api_v1_requests", "message_inbox", "tasks"):
                assert db.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"] == 1
    conn, response, name, resumed = stream(task, snapshot["cursor"])
    response.close()
    conn.close()
    assert name == b"event: task.status" and resumed["status"] == "running"
    assert resumed["task_id"] == identity and int(resumed["cursor"]) > int(snapshot["cursor"])
    conn, response, name, latest = stream(task)
    response.close()
    conn.close()
    assert name == b"event: snapshot" and latest["status"] == request(task)["status"] == resumed["status"]
    assert int(latest["cursor"]) >= int(resumed["cursor"])
    print("SSE resume matched fresh snapshot; one key, one receipt, one task.")
    step("drain")
    wait(lambda: request("/health/read", gateway="gateway-b", auth=False, expected=None) == 503)
    request(loc, gateway="gateway-b", expected=503)
    step("recover")
    health("read", 200)
    assert request(loc)["task_id"] == identity
    step("admit")
    health("ready", 200)
    time.sleep(6)
    for gateway in ("gateway-a", "gateway-b"):
        for _ in range(4):
            assert request(loc, gateway=gateway)["task_id"] == identity
    request("/health/read", gateway="crossed", expected=503, auth=False)
    print("Last node removed, then recovered via API A; receipt loss 0.")


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("Assertions must be enabled")
    if sys.argv[1:] == ["seed"] and os.getenv("INGRESS_TEST_CLIENT") == "1":
        seed()
    elif sys.argv[1:] == ["verify"] and os.getenv("INGRESS_TEST_CLIENT") == "1":
        verify()
    elif not sys.argv[1:]:
        run_lab()
    else:
        raise SystemExit("Run without arguments")
